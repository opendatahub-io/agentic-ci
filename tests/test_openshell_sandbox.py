"""Tests for OpenShell sandbox lifecycle commands."""

import contextlib
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest
import yaml

import agentic_ci.backends.openshell as openshell_backend
from agentic_ci import log, toolchains
from agentic_ci import sandbox_profile as sandbox_profile_module
from agentic_ci.backends import create_backend
from agentic_ci.backends.openshell import gateway, sandbox
from agentic_ci.backends.openshell import provider as openshell_provider
from agentic_ci.backends.openshell import steps as step_runner
from agentic_ci.backends.openshell.policy import (
    BASE_POLICY,
    EGRESS_PRESETS,
    ENCODED_SLASH_HOSTS,
    phase_endpoints,
)
from agentic_ci.backends.openshell.provider import PROVIDER_NAME
from agentic_ci.backends.openshell.provision import OpenShellInstaller
from agentic_ci.harness import ClaudeCodeHarness, CodexHarness, OpenCodeHarness
from agentic_ci.sandbox_profile import (
    Resources,
    SandboxProfile,
    is_raw_endpoint,
    parse_profile,
    profile_hash,
)

# ``openshell policy get --base -o json`` from the September 2026 spike
# (OpenShell v0.0.116-rhaiv.1, openai auth), trimmed to three agent rules.
POLICY_GET_BASE = json.loads(
    (Path(__file__).parent / "fixtures" / "openshell_policy_get_base.json").read_text()
)
SHIM = sandbox.SANDBOX_SETUP_SHIM
PARKED = sandbox.PARKED_BINARY_PREFIX
NPM = "registry.npmjs.org:443:read-only:rest:enforce"
GOPROXY = "proxy.golang.org:443:read-only:rest:enforce"
_L7_READ_ONLY = {"access": "read-only", "protocol": "rest", "enforcement": "enforce"}
# npm and pnpm request scoped packages as /@scope%2fname, so the npm preset
# host also allows an encoded slash.
_NPM_L7 = {**_L7_READ_ONLY, "allow_encoded_slash": True}
# The main process of the September 2026 nested-OpenShell probe sandbox.
MAIN = sandbox.MainProcess(pid=19, start_time=214392511)
_PHASE_STEPS = (
    "find_main_process",
    "stop_leftover_processes",
    "provider_env_state",
    "detach_provider",
    "apply_phase_policy",
    "attach_provider",
    "wait_for_provider_env",
)


@contextlib.contextmanager
def _phase_steps():
    """Patch what a profile setup or phase switch runs in the sandbox.

    One Mock stands in for every step, so ``steps.mock_calls`` is their order.
    """
    steps = mock.Mock()
    steps.find_main_process.return_value = MAIN
    steps.provider_env_state.return_value = "ATTACHED"
    with contextlib.ExitStack() as stack:
        for name in _PHASE_STEPS:
            stack.enter_context(mock.patch.object(sandbox, name, getattr(steps, name)))
        yield steps


def _with_credential_binding(output):
    """The ``.policy`` of *output* with a credential binding on each GCP endpoint.

    Bindings like these come from sandbox policies written for OpenShell's
    endpointless google-cloud provider. agentic-ci no longer writes them, but
    a phase switch must still carry any endpoint field through unchanged.
    """
    policy = copy.deepcopy(output["policy"])
    for rule in policy["network_policies"].values():
        for endpoint in rule.get("endpoints", []):
            if endpoint.get("host", "").endswith("googleapis.com"):
                endpoint["credential_binding"] = {"provider": PROVIDER_NAME}
                endpoint["allow_uninspected_credentials"] = True
    return policy


def _without_policy_flag(args):
    """Drop the ``--policy <tempfile>`` pair, whose path differs per call."""
    index = args.index("--policy")
    return args[:index] + args[index + 2 :]


@pytest.fixture(autouse=True)
def gateway_config_current():
    """Treat the on-disk gateway config as matching the environment by default."""
    with mock.patch("agentic_ci.backends.openshell.gateway.config_is_current", return_value=True):
        yield


@pytest.fixture(autouse=True)
def provider_profile_current():
    """Treat the gateway's copy of a reused provider's profile as current by default."""
    with mock.patch(
        "agentic_ci.backends.openshell.provider.ensure_auth_mode_profile", return_value=False
    ):
        yield


def _profile_identity(harness, image, auth_mode, profile, main=MAIN):
    """A saved identity for a profile sandbox, with its main process recorded."""
    identity = openshell_backend._sandbox_identity(harness, image, auth_mode, profile=profile)
    if main is not None:
        identity["main_process"] = main.to_record()
    return identity


@pytest.fixture
def created():
    """Create a sandbox and return the argv passed to OpenShell."""

    def _create(**kwargs):
        with (
            mock.patch.object(sandbox, "_run") as run,
            mock.patch.object(sandbox, "_apply_policy"),
        ):
            sandbox.create(**kwargs)
        return run.call_args_list[0].args[0]

    return _create


class TestCreateResourceFlags:
    def test_no_resource_flags_by_default(self, created):
        assert _without_policy_flag(created()) == [
            "openshell",
            "sandbox",
            "create",
            "--name",
            sandbox.SANDBOX_NAME,
            "--no-tty",
            "--no-auto-providers",
            "--provider",
            PROVIDER_NAME,
            "--detach",
            "--",
            "sleep",
            "infinity",
        ]

    def test_resource_limits_are_passed(self, created):
        args = created(memory="8Gi", cpu="2.5", gpu=1)
        assert args[args.index("--memory") + 1] == "8Gi"
        assert args[args.index("--cpu") + 1] == "2.5"
        assert args[args.index("--gpu") + 1] == "1"

    def test_resource_flags_precede_the_command_terminator(self, created):
        args = created(memory="8Gi", cpu="4", gpu=1)
        terminator = args.index("--")
        for flag in ("--memory", "--cpu", "--gpu"):
            assert args.index(flag) < terminator

    def test_resource_flags_combine_with_image_and_approval_mode(self, created):
        args = created(image="quay.io/example/sandbox:1", approval_mode="ask", memory="8Gi")
        assert args[args.index("--from") + 1] == "quay.io/example/sandbox:1"
        assert args[args.index("--approval-mode") + 1] == "ask"
        assert args[args.index("--memory") + 1] == "8Gi"

    @pytest.mark.parametrize("value", [None, "", 0])
    def test_falsy_values_leave_the_flag_off(self, created, value):
        args = created(memory=value, cpu=value, gpu=value)
        assert "--memory" not in args
        assert "--cpu" not in args
        assert "--gpu" not in args


class TestBackendPassesResourcesThrough:
    def test_create_backend_accepts_resource_kwargs(self):
        backend = create_backend(
            "openshell",
            harness=mock.Mock(),
            memory="8Gi",
            cpu="4",
            gpu=1,
        )
        assert (backend.memory, backend.cpu, backend.gpu) == ("8Gi", "4", 1)

    def test_defaults_to_no_resource_request(self):
        backend = create_backend("openshell", harness=mock.Mock())
        assert (backend.memory, backend.cpu, backend.gpu) == (None, None, None)


def test_create_attaches_no_provider_for_oauth():
    with (
        mock.patch.object(sandbox, "_run") as run,
        mock.patch.object(sandbox, "_apply_policy"),
    ):
        sandbox.create(auth_mode="oauth")

    create_args = run.call_args_list[0].args[0]
    assert "--no-auto-providers" in create_args
    assert "--provider" not in create_args


def test_create_uses_detached_persistent_main_process():
    with (
        mock.patch.object(sandbox, "_run") as run,
        mock.patch.object(sandbox, "_apply_policy"),
    ):
        sandbox.create(image="codex-sandbox:latest")

    create_args = run.call_args.args[0]
    assert "--detach" in create_args
    assert create_args[-3:] == ["--", "sleep", "infinity"]


class TestDeleteWaitsForCleanup:
    """Since OpenShell v0.1.11 the gateway deletes sandboxes in the background."""

    # What `openshell sandbox get` prints on stderr for a missing sandbox,
    # and an unrelated failure that must not read as a completed deletion.
    # subprocess returns bytes without text=True, like the real polls.
    _GONE = (
        "Error:   × code: 'Some requested entity was not found', message: \"sandbox not found\"\n"
    ).encode()
    _TRANSIENT = "Error:   × connect error: transport error\n".encode()

    @staticmethod
    def _fake_run(results):
        """A stand-in for ``sandbox._run``: the delete, then the get polls."""

        def run(args, **kwargs):
            assert args[:3] in (
                ["openshell", "sandbox", "delete"],
                ["openshell", "sandbox", "get"],
            )
            if args[2] == "get":
                assert kwargs.get("capture_output"), "polls must capture their output"
                assert kwargs.get("timeout") == sandbox._DELETE_POLL_TIMEOUT_SECONDS, (
                    "polls must be bounded"
                )
            return results.pop(0)

        return run

    def test_returns_without_sleeping_when_the_sandbox_is_already_gone(self):
        results = [
            _completed(0),  # sandbox delete
            _completed(1, stderr=self._GONE),  # sandbox get: sandbox gone
        ]
        fake_time = _fake_time()
        with (
            mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)) as run,
            mock.patch.object(sandbox, "time", fake_time),
        ):
            sandbox.delete()
        assert not results
        assert run.call_count == 2
        fake_time.sleep.assert_not_called()

    def test_waits_until_the_sandbox_is_gone(self):
        results = [
            _completed(0),  # sandbox delete
            _completed(0),  # sandbox get: cleanup still pending
            _completed(0),  # sandbox get: cleanup still pending
            _completed(1, stderr=self._GONE),  # sandbox get: sandbox gone
        ]
        fake_time = _fake_time()
        with (
            mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)) as run,
            mock.patch.object(sandbox, "time", fake_time),
        ):
            sandbox.delete()
        assert not results
        assert run.call_count == 4
        assert fake_time.sleep.call_count == 2
        assert [c.args[0] for c in fake_time.sleep.call_args_list] == [
            sandbox._DELETE_POLL_SECONDS
        ] * 2

    def test_a_poll_error_without_the_not_found_message_keeps_waiting(self):
        results = [
            _completed(0),  # sandbox delete
            _completed(1, stderr=self._TRANSIENT),  # sandbox get: gateway error
            _completed(1, stderr=self._GONE),  # sandbox get: sandbox gone
        ]
        with (
            mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)) as run,
            mock.patch.object(sandbox, "time", _fake_time()),
        ):
            sandbox.delete()
        assert not results
        assert run.call_count == 3

    def test_raises_when_the_deletion_never_finishes(self):
        with (
            mock.patch.object(sandbox, "_run", side_effect=lambda *a, **k: _completed(0)) as run,
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            pytest.raises(RuntimeError, match="deletion did not finish"),
        ):
            sandbox.delete()
        assert run.call_count == 4  # the delete, then three get polls

    def test_a_hung_poll_keeps_waiting_and_names_the_failure(self):
        def run(args, **kwargs):
            if args[2] == "delete":
                return _completed(0)
            raise subprocess.TimeoutExpired(args, sandbox._DELETE_POLL_TIMEOUT_SECONDS)

        with (
            mock.patch.object(sandbox, "_run", side_effect=run) as calls,
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            pytest.raises(RuntimeError, match="sandbox get timed out"),
        ):
            sandbox.delete()
        assert calls.call_count == 4  # the delete, then three get polls

    def test_a_hung_delete_command_falls_through_to_the_wait_loop(self):
        # The gateway's delete RPC awaits the compute driver, so a wedged
        # driver can hang the accept stage itself; it is bounded like the
        # polls, and a hung accept falls through to the wait loop, the
        # single stall oracle. The record stays present, so the wait ends
        # with the stall-family RuntimeError.
        def run(args, **kwargs):
            if args[2] == "delete":
                assert kwargs.get("timeout") == sandbox._DELETE_ACCEPT_TIMEOUT_SECONDS
                raise subprocess.TimeoutExpired(args, sandbox._DELETE_ACCEPT_TIMEOUT_SECONDS)
            return _completed(0)  # sandbox get: cleanup still pending

        with (
            mock.patch.object(sandbox, "_run", side_effect=run) as calls,
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            pytest.raises(
                RuntimeError,
                match="deletion did not finish within 60s; last poll: the sandbox was"
                " still present \\(the initial delete command also did not return"
                " within 60s\\)",
            ),
        ):
            sandbox.delete()
        assert calls.call_count == 4  # the hung delete, then three get polls

    def test_a_hung_delete_command_with_a_disappearing_record_returns_cleanly(self):
        # A slow-but-healthy accept under load: the gateway took the
        # deletion anyway, the record disappears, and delete() returns
        # normally with no gateway restart.
        gets = [
            _completed(0),  # sandbox get: cleanup still pending
            _completed(1, stderr=self._GONE),  # sandbox get: sandbox gone
        ]

        def run(args, **kwargs):
            if args[2] == "delete":
                assert kwargs.get("timeout") == sandbox._DELETE_ACCEPT_TIMEOUT_SECONDS
                raise subprocess.TimeoutExpired(args, sandbox._DELETE_ACCEPT_TIMEOUT_SECONDS)
            return gets.pop(0)

        fake_time = _fake_time()
        with (
            mock.patch.object(sandbox, "_run", side_effect=run) as calls,
            mock.patch.object(sandbox, "time", fake_time),
        ):
            sandbox.delete()
        assert not gets
        assert calls.call_count == 3

    def test_a_lasting_gateway_error_surfaces_in_the_timeout(self):
        def run(args, **kwargs):
            if args[2] == "delete":
                return _completed(0)
            return _completed(1, stderr=self._TRANSIENT)

        with (
            mock.patch.object(sandbox, "_run", side_effect=run) as calls,
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            pytest.raises(RuntimeError, match="connect error: transport error"),
        ):
            sandbox.delete()
        assert calls.call_count == 4  # the delete, then three get polls


class TestReclaimStalledContainers:
    """reclaim_stalled_containers(record_id) stops the stalled sandbox's containers by label."""

    _ID = "sandbox-id-abc123"
    _RECORD = json.dumps({"id": _ID, "name": "ci", "workspace": "default", "phase": "Deleting"})
    _SOCKET = "/run/user/1234/podman/podman.sock"
    _URL = f"unix://{_SOCKET}"
    # What `openshell sandbox get` prints on stderr once the record is gone.
    _GONE = (
        "Error:   × code: 'Some requested entity was not found', message: \"sandbox not found\"\n"
    ).encode()

    @pytest.fixture(autouse=True)
    def _socket(self, monkeypatch):
        """Pin the socket the gateway's driver recorded, so every reclaim argv is deterministic."""
        monkeypatch.setattr(gateway, "driver_socket", lambda: self._SOCKET)

    @staticmethod
    def _podman_ps(*containers):
        # Each container is an (id, name) pair; rows are "id<tab>name".
        return _completed(
            0, stdout="".join(f"{cid}\t{name}\n" for cid, name in containers).encode()
        )

    @staticmethod
    def _podman_volume_ls(*names):
        return _completed(0, stdout="".join(f"{name}\n" for name in names).encode())

    @staticmethod
    def _podman_secret_ls(*secrets):
        # Each secret is an (id, name) pair; rows are "id<tab>name".
        return _completed(0, stdout="".join(f"{sid}\t{name}\n" for sid, name in secrets).encode())

    @staticmethod
    def _no_resources():
        # The four extra calls the reclaim makes once the containers are
        # gone and nothing lingers: volume ls, confirmation volume ls,
        # secret ls, confirmation secret ls.
        return [_completed(0, stdout="")] * 4

    @staticmethod
    def _subcommand(args):
        # argv is ["podman", "--url", <url>, <subcommand>, ...]
        return args[3] if len(args) > 3 else ""

    def _fake_run(self, results):
        """A stand-in for ``sandbox._run``: ps/volume/secret listings, batched rms, re-lists."""

        def run(args, **kwargs):
            return results.pop(0)

        return run

    def test_podman_url_args_use_the_recorded_socket_not_the_env(self, monkeypatch):
        # The driver's socket was fixed when the gateway process started; a
        # changed environment must not redirect the reclaim to another store.
        monkeypatch.setenv("OPENSHELL_PODMAN_SOCKET", "/var/run/env.sock")
        monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/4242")
        monkeypatch.setenv("CONTAINER_CONNECTION", "remote-store")
        monkeypatch.setattr(gateway, "driver_socket", lambda: self._SOCKET)
        assert sandbox._podman_url_args() == ["--url", self._URL]

    def test_podman_url_args_fail_closed_without_a_recorded_socket(self, monkeypatch):
        # The env vars are deliberately set to lure a fall-back to the live
        # environment; without the gateway's record the reclaim must refuse.
        monkeypatch.setenv("OPENSHELL_PODMAN_SOCKET", "/var/run/env.sock")
        monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/4242")
        monkeypatch.setattr(gateway, "driver_socket", lambda: None)
        with pytest.raises(RuntimeError, match="could not determine the podman store"):
            sandbox._podman_url_args()

    def test_podman_url_args_percent_encode_a_path_the_cli_would_decode(self, monkeypatch):
        # The compute driver dials the recorded path literally, while the
        # podman CLI decodes URL escapes in --url, so a raw path with %xx (or
        # a space) must be encoded to reach the driver's socket.
        monkeypatch.setattr(gateway, "driver_socket", lambda: "/tmp/pod%2Fx sock")
        assert sandbox._podman_url_args() == ["--url", "unix:///tmp/pod%252Fx%20sock"]

    def test_a_missing_recorded_socket_fails_every_podman_call_closed(self, monkeypatch):
        # Every podman call in the reclaim path goes through
        # _podman_url_args(); a missing record must fail all of them before a
        # podman process is spawned, and the env vars are not consulted.
        monkeypatch.setenv("OPENSHELL_PODMAN_SOCKET", "/var/run/env.sock")
        monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/4242")
        monkeypatch.setattr(gateway, "driver_socket", lambda: None)
        with mock.patch.object(sandbox, "_run", side_effect=AssertionError("podman was called")):
            with pytest.raises(RuntimeError, match="could not determine the podman store"):
                sandbox._labeled_containers("sandbox-id-record")
            with pytest.raises(RuntimeError, match="could not determine the podman store"):
                sandbox._labeled_volumes("sandbox-id-record")
            with pytest.raises(RuntimeError, match="could not determine the podman store"):
                sandbox._sandbox_secrets("sandbox-id-record")
            with pytest.raises(RuntimeError, match="could not determine the podman store"):
                sandbox.reclaim_stalled_containers("sandbox-id-record")

    def test_sandbox_id_returns_the_id(self):
        with mock.patch.object(
            sandbox, "_run", return_value=_completed(0, stdout=self._RECORD.encode())
        ) as run:
            assert sandbox.sandbox_id() == self._ID
        args, kwargs = run.call_args
        assert args[0] == ["openshell", "sandbox", "get", "ci", "-o", "json"]
        assert kwargs.get("capture_output")
        assert kwargs.get("timeout") == sandbox._RECLAIM_GET_TIMEOUT_SECONDS

    def test_sandbox_id_raises_on_a_nonzero_exit(self):
        with mock.patch.object(
            sandbox, "_run", return_value=_completed(1, stderr=b"Error: gateway down\n")
        ):
            with pytest.raises(RuntimeError, match="could not read the OpenShell sandbox record"):
                sandbox.sandbox_id()

    def test_sandbox_id_returns_none_when_the_record_is_gone(self):
        with mock.patch.object(sandbox, "_run", return_value=_completed(1, stderr=self._GONE)):
            assert sandbox.sandbox_id() is None

    def test_sandbox_id_raises_on_a_timeout(self):
        expired = subprocess.TimeoutExpired(["openshell"], sandbox._RECLAIM_GET_TIMEOUT_SECONDS)
        with mock.patch.object(sandbox, "_run", side_effect=expired):
            with pytest.raises(RuntimeError, match="could not read the OpenShell sandbox record"):
                sandbox.sandbox_id()

    def test_sandbox_id_raises_when_the_openshell_cli_is_missing(self):
        with mock.patch.object(sandbox, "_run", side_effect=FileNotFoundError("openshell")):
            with pytest.raises(RuntimeError, match="openshell CLI is not installed or not on PATH"):
                sandbox.sandbox_id()

    def test_sandbox_id_raises_on_malformed_json(self):
        with mock.patch.object(sandbox, "_run", return_value=_completed(0, stdout=b"not json {")):
            with pytest.raises(RuntimeError, match="could not read the OpenShell sandbox record"):
                sandbox.sandbox_id()

    @pytest.mark.parametrize(
        "record",
        [
            json.dumps({"name": "ci", "workspace": "default", "phase": "Deleting"}),
            json.dumps({"id": "", "name": "ci"}),
            json.dumps({"id": 123, "name": "ci"}),
            json.dumps(["not-a-dict"]),
        ],
    )
    def test_sandbox_id_raises_on_a_record_without_an_id(self, record):
        with mock.patch.object(sandbox, "_run", return_value=_completed(0, stdout=record.encode())):
            with pytest.raises(RuntimeError, match="could not read the OpenShell sandbox record"):
                sandbox.sandbox_id()

    def test_record_returns_the_parsed_record(self):
        with mock.patch.object(
            sandbox, "_run", return_value=_completed(0, stdout=self._RECORD.encode())
        ) as run:
            record = sandbox.record()
        assert record == json.loads(self._RECORD)
        args, kwargs = run.call_args
        assert args[0] == ["openshell", "sandbox", "get", "ci", "-o", "json"]
        assert kwargs.get("capture_output")
        assert kwargs.get("timeout") == sandbox._RECLAIM_GET_TIMEOUT_SECONDS

    def test_reclaim_targets_the_captured_id_and_never_re_gets_the_record(self):
        # A concurrent process can recreate a sandbox named 'ci' at any time
        # during the delete wait; the reclaim must run against the id the
        # caller captured before the deletion, with no name lookup of its
        # own.
        results = [
            self._podman_ps(("id-one", "abc-one")),  # ps listing
            _completed(0),  # batched rm -f
            _completed(0, stdout=""),  # confirmation ps
            *self._no_resources(),  # volume and secret listings and confirmations
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)) as run:
            assert sandbox.reclaim_stalled_containers(self._ID) == ["abc-one"]
        argvs = [call.args[0] for call in run.call_args_list]
        assert not any(argv[0] == "openshell" for argv in argvs)
        filter_arg = f"label={sandbox._SANDBOX_ID_LABEL}={self._ID}"
        assert argvs[0][argvs[0].index("--filter") + 1] == filter_arg

    def test_reclaim_removes_labeled_containers_and_verifies_the_label_is_gone(self):
        results = [
            self._podman_ps(("id-one", "abc-one"), ("id-two", "abc-two")),  # ps listing
            _completed(0),  # one batched rm -f for both ids
            _completed(0, stdout=""),  # ps: empty
            *self._no_resources(),  # volume and secret listings and confirmations
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)) as run:
            assert sandbox.reclaim_stalled_containers(self._ID) == ["abc-one", "abc-two"]
        calls = run.call_args_list
        assert all(call.args[0][0] == "podman" for call in calls)
        filter_arg = f"label={sandbox._SANDBOX_ID_LABEL}={self._ID}"
        for call in (calls[0], calls[2]):
            args, kwargs = call
            assert args[0] == [
                "podman",
                "--url",
                self._URL,
                "ps",
                "-a",
                "--no-trunc",
                "--filter",
                filter_arg,
                "--format",
                "{{.ID}}\t{{.Names}}",
            ]
            # The label goes as one argv element, never through a shell.
            assert "shell" not in kwargs
            assert kwargs.get("capture_output")
            assert kwargs.get("timeout") == sandbox._RECLAIM_PODMAN_TIMEOUT_SECONDS
        # One batched rm -f carries every id; names are only for humans.
        rm_calls = [call for call in calls if self._subcommand(call.args[0]) == "rm"]
        assert len(rm_calls) == 1
        assert rm_calls[0].args[0] == ["podman", "--url", self._URL, "rm", "-f", "id-one", "id-two"]
        assert rm_calls[0].kwargs.get("capture_output")
        assert rm_calls[0].kwargs.get("timeout") == sandbox._RECLAIM_PODMAN_TIMEOUT_SECONDS
        assert not results

    def test_every_podman_argv_in_the_reclaim_path_pins_the_socket(self):
        results = [
            self._podman_ps(("id-one", "abc-one")),  # ps listing
            _completed(0),  # batched rm -f
            _completed(0, stdout=""),  # confirmation ps
            *self._no_resources(),  # volume and secret listings and confirmations
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)) as run:
            sandbox.reclaim_stalled_containers(self._ID)
        podman_argvs = [call.args[0] for call in run.call_args_list if call.args[0][0] == "podman"]
        assert [self._subcommand(args) for args in podman_argvs] == [
            "ps",
            "rm",
            "ps",
            "volume",
            "volume",
            "secret",
            "secret",
        ]
        for args in podman_argvs:
            assert args[1:3] == ["--url", self._URL]

    @pytest.mark.parametrize("row", [b"abc-one\n", b"id-one\textra\textra\n", b"\tabc-one\n"])
    def test_reclaim_raises_when_the_ps_listing_prints_a_malformed_row(self, row):
        results = [
            _completed(0, stdout=row),  # ps: not <id><tab><name>
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)):
            with pytest.raises(RuntimeError, match="could not list the containers"):
                sandbox.reclaim_stalled_containers(self._ID)

    def test_reclaim_with_no_labeled_containers_returns_empty(self):
        results = [
            _completed(0, stdout=""),  # ps: nothing
            _completed(0, stdout=""),  # ps: confirmation still nothing
            *self._no_resources(),  # volume and secret listings and confirmations
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)) as run:
            assert sandbox.reclaim_stalled_containers(self._ID) == []
            assert run.call_count == 6

    def test_reclaim_raises_naming_the_survivors_when_the_removal_fails(self):
        results = [
            self._podman_ps(("id-one", "abc-one")),  # ps: one leftover
            _completed(1, stderr=b"Error: cannot stop container\n"),  # rm -f: advisory failure
            self._podman_ps(("id-one", "abc-one")),  # confirmation: abc-one survived
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)):
            with pytest.raises(RuntimeError, match="still present after removal: abc-one"):
                sandbox.reclaim_stalled_containers(self._ID)

    def test_reclaim_succeeds_when_a_container_vanishes_before_the_removal(self):
        # The stalled cleanup can finish a container late, between the
        # listing and the rm: podman rm -f errors on the missing name,
        # which is not a cleanup failure.
        results = [
            self._podman_ps(("id-one", "abc-one")),  # ps: one leftover
            _completed(1, stderr=b"Error: no such container\n"),  # rm -f on the gone id
            _completed(0, stdout=""),  # confirmation: nothing remains
            *self._no_resources(),  # volume and secret listings and confirmations
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)):
            assert sandbox.reclaim_stalled_containers(self._ID) == ["abc-one"]

    def test_reclaim_succeeds_when_the_removal_times_out_and_nothing_remains(self):
        ps_results = [
            self._podman_ps(("id-one", "abc-one")),
            _completed(0, stdout=""),  # confirmation: nothing remains
            *self._no_resources(),
        ]

        def run(args, **kwargs):
            if self._subcommand(args) == "rm":
                raise subprocess.TimeoutExpired(args, sandbox._RECLAIM_PODMAN_TIMEOUT_SECONDS)
            return ps_results.pop(0)

        with mock.patch.object(sandbox, "_run", side_effect=run):
            assert sandbox.reclaim_stalled_containers(self._ID) == ["abc-one"]

    def test_reclaim_raises_naming_the_survivors_when_the_removal_times_out(self):
        ps_results = [
            self._podman_ps(("id-one", "abc-one")),
            self._podman_ps(("id-one", "abc-one")),
        ]

        def run(args, **kwargs):
            if self._subcommand(args) == "rm":
                raise subprocess.TimeoutExpired(args, sandbox._RECLAIM_PODMAN_TIMEOUT_SECONDS)
            return ps_results.pop(0)

        with mock.patch.object(sandbox, "_run", side_effect=run):
            with pytest.raises(RuntimeError, match="still present after removal: abc-one"):
                sandbox.reclaim_stalled_containers(self._ID)

    def test_reclaim_succeeds_when_podman_disappears_during_removal_and_nothing_remains(self):
        ps_results = [
            self._podman_ps(("id-one", "abc-one")),
            _completed(0, stdout=""),  # confirmation: nothing remains
            *self._no_resources(),
        ]

        def run(args, **kwargs):
            if self._subcommand(args) == "rm":
                raise FileNotFoundError("podman")
            return ps_results.pop(0)

        with mock.patch.object(sandbox, "_run", side_effect=run):
            assert sandbox.reclaim_stalled_containers(self._ID) == ["abc-one"]

    def test_reclaim_raises_naming_the_survivors_when_podman_disappears_during_removal(self):
        ps_results = [
            self._podman_ps(("id-one", "abc-one")),
            self._podman_ps(("id-one", "abc-one")),
        ]

        def run(args, **kwargs):
            if self._subcommand(args) == "rm":
                raise FileNotFoundError("podman")
            return ps_results.pop(0)

        with mock.patch.object(sandbox, "_run", side_effect=run):
            with pytest.raises(RuntimeError, match="still present after removal: abc-one"):
                sandbox.reclaim_stalled_containers(self._ID)

    def test_reclaim_succeeds_when_the_removal_spawn_is_denied_and_nothing_remains(self):
        # A spawn-level OSError other than FileNotFoundError (EAGAIN, a
        # PermissionError) is advisory for the same reason a nonzero exit
        # is: the confirmation re-list decides.
        ps_results = [
            self._podman_ps(("id-one", "abc-one")),
            _completed(0, stdout=""),  # confirmation: nothing remains
            *self._no_resources(),
        ]

        def run(args, **kwargs):
            if self._subcommand(args) == "rm":
                raise PermissionError("spawn denied")
            return ps_results.pop(0)

        with mock.patch.object(sandbox, "_run", side_effect=run):
            assert sandbox.reclaim_stalled_containers(self._ID) == ["abc-one"]

    def test_reclaim_raises_naming_the_survivors_when_the_removal_spawn_is_denied(self):
        ps_results = [
            self._podman_ps(("id-one", "abc-one")),
            self._podman_ps(("id-one", "abc-one")),
        ]

        def run(args, **kwargs):
            if self._subcommand(args) == "rm":
                raise PermissionError("spawn denied")
            return ps_results.pop(0)

        with mock.patch.object(sandbox, "_run", side_effect=run):
            with pytest.raises(RuntimeError, match="still present after removal: abc-one"):
                sandbox.reclaim_stalled_containers(self._ID)

    def test_reclaim_raises_when_a_container_remains_after_removal(self):
        results = [
            self._podman_ps(("id-one", "abc-one"), ("id-two", "abc-two")),  # ps: two leftovers
            _completed(0),  # one batched rm -f for both ids
            self._podman_ps(("id-two", "abc-two")),  # ps: abc-two survived
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)):
            with pytest.raises(RuntimeError, match="abc-two"):
                sandbox.reclaim_stalled_containers(self._ID)

    def test_reclaim_raises_when_the_ps_listing_fails(self):
        # A persistent nonzero ps exit is retried _RECLAIM_RETRY_ATTEMPTS
        # times before it fails the reclaim.
        results = [
            _completed(125, stderr=b"Error: podman socket unavailable\n"),  # ps, attempt 1
            _completed(125, stderr=b"Error: podman socket unavailable\n"),  # ps, attempt 2
            _completed(125, stderr=b"Error: podman socket unavailable\n"),  # ps, attempt 3
        ]
        with (
            mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)) as run,
            mock.patch.object(sandbox, "time", _fake_time()),
        ):
            with pytest.raises(RuntimeError, match="could not list the containers"):
                sandbox.reclaim_stalled_containers(self._ID)
        ps_calls = [call for call in run.call_args_list if self._subcommand(call.args[0]) == "ps"]
        assert len(ps_calls) == sandbox._RECLAIM_RETRY_ATTEMPTS

    def test_reclaim_retries_a_transient_ps_failure_and_proceeds(self):
        ps_results = iter(
            [
                _completed(125, stderr=b"Error: podman socket unavailable\n"),  # ps, attempt 1
                self._podman_ps(("id-one", "abc-one")),  # ps, attempt 2: recovered
                _completed(0, stdout=""),  # confirmation ps
            ]
        )

        def run(args, **kwargs):
            if args[0] == "podman" and self._subcommand(args) == "ps":
                return next(ps_results)
            return _completed(0)  # rm

        with (
            mock.patch.object(sandbox, "_run", side_effect=run) as run_mock,
            mock.patch.object(sandbox, "time", _fake_time()),
        ):
            assert sandbox.reclaim_stalled_containers(self._ID) == ["abc-one"]
        assert (
            run_mock.call_count == 8
        )  # two ps attempts, rm, ps confirmation, 4 volume/secret calls
        ps_calls = [
            call for call in run_mock.call_args_list if self._subcommand(call.args[0]) == "ps"
        ]
        assert len(ps_calls) == 3

    def test_reclaim_raises_when_podman_is_missing(self):
        def run(args, **kwargs):
            raise FileNotFoundError("podman")

        with mock.patch.object(sandbox, "_run", side_effect=run):
            with pytest.raises(RuntimeError, match="could not list the containers"):
                sandbox.reclaim_stalled_containers(self._ID)

    def test_reclaim_raises_when_the_ps_listing_times_out(self):
        def run(args, **kwargs):
            raise subprocess.TimeoutExpired(args, sandbox._RECLAIM_PODMAN_TIMEOUT_SECONDS)

        with mock.patch.object(sandbox, "_run", side_effect=run):
            with pytest.raises(RuntimeError, match="podman ps timed out after 60s"):
                sandbox.reclaim_stalled_containers(self._ID)

    def test_reclaim_removes_labeled_volumes_and_secrets_and_verifies_they_are_gone(self, capsys):
        results = [
            self._podman_ps(),  # ps: no leftover containers
            _completed(0, stdout=""),  # ps: confirmation still empty
            self._podman_volume_ls("openshell-sandbox-x-workspace", "openshell-control-x"),
            _completed(0),  # batched volume rm
            _completed(0, stdout=""),  # volume ls: empty
            self._podman_secret_ls(
                ("id-secret-1", "openshell-token-x"),
                ("id-secret-2", "openshell-resolver-x"),
            ),
            _completed(0),  # batched secret rm
            _completed(0, stdout=""),  # secret ls: empty
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)) as run:
            assert sandbox.reclaim_stalled_containers(self._ID) == []
        calls = run.call_args_list
        filter_arg = f"label={sandbox._SANDBOX_ID_LABEL}={self._ID}"
        volume_ls_argvs = [
            call.args[0]
            for call in calls
            if call.args[0][:4] == ["podman", "--url", self._URL, "volume"] and "ls" in call.args[0]
        ]
        assert len(volume_ls_argvs) == 2
        for argv in volume_ls_argvs:
            assert argv == [
                "podman",
                "--url",
                self._URL,
                "volume",
                "ls",
                "--filter",
                filter_arg,
                "--format",
                "{{.Name}}",
            ]
        volume_rm_argvs = [
            call.args[0]
            for call in calls
            if call.args[0][:4] == ["podman", "--url", self._URL, "volume"] and "rm" in call.args[0]
        ]
        assert volume_rm_argvs == [
            [
                "podman",
                "--url",
                self._URL,
                "volume",
                "rm",
                "openshell-sandbox-x-workspace",
                "openshell-control-x",
            ]
        ]
        # The driver creates its secrets without labels, so the reclaim
        # matches the per-id name pattern anchored on the captured id.
        secret_ls_argvs = [
            call.args[0]
            for call in calls
            if call.args[0][:4] == ["podman", "--url", self._URL, "secret"] and "ls" in call.args[0]
        ]
        assert len(secret_ls_argvs) == 2
        for argv in secret_ls_argvs:
            assert argv == [
                "podman",
                "--url",
                self._URL,
                "secret",
                "ls",
                "--filter",
                f"name=^openshell-.*-\\Q{self._ID}\\E$",
                "--format",
                "{{.ID}}\t{{.Name}}",
            ]
        secret_rm_argvs = [
            call.args[0]
            for call in calls
            if call.args[0][:4] == ["podman", "--url", self._URL, "secret"] and "rm" in call.args[0]
        ]
        assert secret_rm_argvs == [
            ["podman", "--url", self._URL, "secret", "rm", "id-secret-1", "id-secret-2"]
        ]
        assert not results
        out = capsys.readouterr().out
        assert "volumes by label: openshell-sandbox-x-workspace, openshell-control-x" in out
        assert "secrets: openshell-token-x, openshell-resolver-x" in out

    def test_reclaim_raises_naming_the_surviving_volumes(self):
        results = [
            self._podman_ps(),  # ps: no leftover containers
            _completed(0, stdout=""),  # ps: confirmation still empty
            self._podman_volume_ls("openshell-sandbox-x-workspace"),  # volume ls
            _completed(0),  # batched volume rm
            self._podman_volume_ls("openshell-sandbox-x-workspace"),  # volume ls: survived
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)):
            with pytest.raises(
                RuntimeError,
                match="volumes: still present after removal: openshell-sandbox-x-workspace",
            ):
                sandbox.reclaim_stalled_containers(self._ID)

    def test_reclaim_raises_naming_the_surviving_secrets(self):
        results = [
            self._podman_ps(),  # ps: no leftover containers
            _completed(0, stdout=""),  # ps: confirmation still empty
            *self._no_resources()[:2],  # volume ls and its confirmation: empty
            self._podman_secret_ls(("id-secret-1", "openshell-token-x")),  # secret ls
            _completed(0),  # batched secret rm
            self._podman_secret_ls(("id-secret-1", "openshell-token-x")),  # survived
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)):
            with pytest.raises(
                RuntimeError, match="secrets: still present after removal: openshell-token-x"
            ):
                sandbox.reclaim_stalled_containers(self._ID)

    def test_reclaim_succeeds_when_a_volume_rm_fails_and_the_confirmation_is_empty(self):
        results = [
            self._podman_ps(),  # ps: no leftover containers
            _completed(0, stdout=""),  # ps: confirmation still empty
            self._podman_volume_ls("openshell-control-x"),  # volume ls
            _completed(1, stderr=b"Error: volume is in use\n"),  # volume rm: advisory failure
            _completed(0, stdout=""),  # volume ls: nothing remains
            *self._no_resources()[2:],  # secret ls and its confirmation: empty
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)):
            assert sandbox.reclaim_stalled_containers(self._ID) == []

    def test_reclaim_succeeds_when_a_secret_rm_fails_and_the_confirmation_is_empty(self):
        results = [
            self._podman_ps(),  # ps: no leftover containers
            _completed(0, stdout=""),  # ps: confirmation still empty
            *self._no_resources()[:2],  # volume ls and its confirmation: empty
            self._podman_secret_ls(("id-secret-1", "openshell-token-x")),  # secret ls
            _completed(1, stderr=b"Error: no such secret\n"),  # secret rm: advisory failure
            _completed(0, stdout=""),  # secret ls: nothing remains
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)):
            assert sandbox.reclaim_stalled_containers(self._ID) == []

    def test_reclaim_succeeds_when_the_volume_rm_spawn_is_denied_and_nothing_remains(self):
        resource_results = [
            self._podman_volume_ls("openshell-control-x"),  # volume ls
            _completed(0, stdout=""),  # volume ls: nothing remains
            *self._no_resources()[2:],  # secret ls and its confirmation: empty
        ]

        def run(args, **kwargs):
            if self._subcommand(args) == "volume" and "rm" in args:
                raise PermissionError("spawn denied")
            return ps_results.pop(0)

        ps_results = [self._podman_ps(), _completed(0, stdout=""), *resource_results]
        with mock.patch.object(sandbox, "_run", side_effect=run):
            assert sandbox.reclaim_stalled_containers(self._ID) == []

    def test_reclaim_succeeds_when_the_secret_rm_spawn_is_denied_and_nothing_remains(self):
        resource_results = [
            *self._no_resources()[:2],  # volume ls and its confirmation: empty
            self._podman_secret_ls(("id-secret-1", "openshell-token-x")),  # secret ls
            _completed(0, stdout=""),  # secret ls: nothing remains
        ]

        def run(args, **kwargs):
            if self._subcommand(args) == "secret" and "rm" in args:
                raise PermissionError("spawn denied")
            return ps_results.pop(0)

        ps_results = [self._podman_ps(), _completed(0, stdout=""), *resource_results]
        with mock.patch.object(sandbox, "_run", side_effect=run):
            assert sandbox.reclaim_stalled_containers(self._ID) == []

    def test_reclaim_succeeds_when_the_secret_rm_times_out_and_nothing_remains(self):
        resource_results = [
            *self._no_resources()[:2],  # volume ls and its confirmation: empty
            self._podman_secret_ls(("id-secret-1", "openshell-token-x")),  # secret ls
            _completed(0, stdout=""),  # secret ls: nothing remains
        ]

        def run(args, **kwargs):
            if self._subcommand(args) == "secret" and "rm" in args:
                raise subprocess.TimeoutExpired(args, sandbox._RECLAIM_PODMAN_TIMEOUT_SECONDS)
            return ps_results.pop(0)

        ps_results = [self._podman_ps(), _completed(0, stdout=""), *resource_results]
        with mock.patch.object(sandbox, "_run", side_effect=run):
            assert sandbox.reclaim_stalled_containers(self._ID) == []

    def test_reclaim_retries_a_transient_volume_ls_failure_and_proceeds(self):
        volume_results = iter(
            [
                _completed(125, stderr=b"Error: connect error\n"),  # volume ls, attempt 1
                self._podman_volume_ls(),  # volume ls, attempt 2: recovered
                _completed(0, stdout=""),  # volume ls: confirmation
            ]
        )
        ps_iter = iter([self._podman_ps(), _completed(0, stdout="")])

        def run(args, **kwargs):
            if self._subcommand(args) == "ps":
                return next(ps_iter)
            if self._subcommand(args) == "volume":
                return next(volume_results)
            return _completed(0, stdout="")  # secret ls and its confirmation

        with (
            mock.patch.object(sandbox, "_run", side_effect=run) as run_mock,
            mock.patch.object(sandbox, "time", _fake_time()),
        ):
            assert sandbox.reclaim_stalled_containers(self._ID) == []
        volume_calls = [
            call for call in run_mock.call_args_list if self._subcommand(call.args[0]) == "volume"
        ]
        assert len(volume_calls) == 3  # one transient failure, the recovered listing, confirmation

    def test_reclaim_retries_a_transient_secret_ls_failure_and_proceeds(self):
        secret_results = iter(
            [
                _completed(125, stderr=b"Error: connect error\n"),  # secret ls, attempt 1
                self._podman_secret_ls(),  # secret ls, attempt 2: recovered
                _completed(0, stdout=""),  # secret ls: confirmation
            ]
        )
        ps_results = iter([self._podman_ps(), _completed(0, stdout="")])
        volume_results = iter([*self._no_resources()[:2]])

        def run(args, **kwargs):
            if self._subcommand(args) == "ps":
                return next(ps_results)
            if self._subcommand(args) == "volume":
                return next(volume_results)
            if self._subcommand(args) == "secret":
                return next(secret_results)
            return _completed(0)  # pragma: no cover - defensive

        with (
            mock.patch.object(sandbox, "_run", side_effect=run) as run_mock,
            mock.patch.object(sandbox, "time", _fake_time()),
        ):
            assert sandbox.reclaim_stalled_containers(self._ID) == []
        secret_calls = [
            call for call in run_mock.call_args_list if self._subcommand(call.args[0]) == "secret"
        ]
        assert len(secret_calls) == 3  # one transient failure, the recovered listing, confirmation

    def test_reclaim_raises_when_the_volume_ls_fails(self):
        def run(args, **kwargs):
            if self._subcommand(args) == "volume":
                return _completed(125, stderr=b"Error: connect error\n")
            if self._subcommand(args) == "ps":
                return ps_results.pop(0)
            return _completed(0, stdout="")  # pragma: no cover - defensive

        ps_results = [self._podman_ps(), _completed(0, stdout="")]
        with (
            mock.patch.object(sandbox, "_run", side_effect=run) as run_mock,
            mock.patch.object(sandbox, "time", _fake_time()),
        ):
            with pytest.raises(RuntimeError, match="could not list the volumes"):
                sandbox.reclaim_stalled_containers(self._ID)
        volume_calls = [
            call for call in run_mock.call_args_list if self._subcommand(call.args[0]) == "volume"
        ]
        assert len(volume_calls) == sandbox._RECLAIM_RETRY_ATTEMPTS

    def test_reclaim_raises_when_the_secret_ls_fails(self):
        def run(args, **kwargs):
            if self._subcommand(args) == "secret":
                return _completed(125, stderr=b"Error: connect error\n")
            if self._subcommand(args) == "volume":
                return vol_results.pop(0)
            return ps_results.pop(0)

        ps_results = [self._podman_ps(), _completed(0, stdout="")]
        vol_results = [_completed(0, stdout=""), _completed(0, stdout="")]
        with (
            mock.patch.object(sandbox, "_run", side_effect=run) as run_mock,
            mock.patch.object(sandbox, "time", _fake_time()),
        ):
            with pytest.raises(RuntimeError, match="could not list the secrets"):
                sandbox.reclaim_stalled_containers(self._ID)
        secret_calls = [
            call for call in run_mock.call_args_list if self._subcommand(call.args[0]) == "secret"
        ]
        assert len(secret_calls) == sandbox._RECLAIM_RETRY_ATTEMPTS

    def test_sandbox_secrets_raises_on_a_malformed_row(self):
        results = [
            _completed(0, stdout=b"not-a-secret-row\n"),  # secret ls: not <id><tab><name>
        ]
        with mock.patch.object(sandbox, "_run", side_effect=self._fake_run(results)):
            with pytest.raises(RuntimeError, match="could not list the secrets"):
                sandbox._sandbox_secrets(self._ID)


class TestRecordAccessors:
    """record_id() and record_is_deleting() are the lenient accessors for the CLI record."""

    def test_record_id_returns_the_id(self):
        assert sandbox.record_id({"id": "sandbox-id-abc123", "phase": "Deleting"}) == (
            "sandbox-id-abc123"
        )

    def test_record_id_keeps_a_padded_id_verbatim(self):
        assert sandbox.record_id({"id": " abc "}) == " abc "

    def test_record_id_returns_none_for_a_none_record(self):
        assert sandbox.record_id(None) is None

    def test_record_id_returns_none_when_the_id_is_missing(self):
        assert sandbox.record_id({"name": "ci", "phase": "Ready"}) is None

    @pytest.mark.parametrize("rid", ["", "   "])
    def test_record_id_returns_none_for_an_empty_or_blank_id(self, rid):
        assert sandbox.record_id({"id": rid}) is None

    @pytest.mark.parametrize("rid", [123, 0, ["id"], {"raw": "id"}, None])
    def test_record_id_returns_none_for_a_non_string_id(self, rid):
        assert sandbox.record_id({"id": rid}) is None

    def test_record_is_deleting_true_for_a_deleting_record(self):
        assert sandbox.record_is_deleting({"id": "x", "phase": "Deleting"}) is True

    @pytest.mark.parametrize("phase", ["Ready", "Creating", "deleting", "", None])
    def test_record_is_deleting_false_for_another_phase(self, phase):
        assert sandbox.record_is_deleting({"id": "x", "phase": phase}) is False

    def test_record_is_deleting_false_when_the_phase_is_missing(self):
        assert sandbox.record_is_deleting({"id": "x"}) is False

    def test_record_is_deleting_false_for_a_none_record(self):
        assert sandbox.record_is_deleting(None) is False


def test_apply_policy_allows_hummingbird_binary_aliases():
    with (
        mock.patch.object(sandbox, "resolve_endpoints", return_value=["github.com:443:full"]),
        mock.patch.object(sandbox, "_run") as run,
    ):
        sandbox._apply_policy(policy_path=None)

    update_args = run.call_args.args[0]
    binary_paths = [
        update_args[index + 1]
        for index, argument in enumerate(update_args)
        if argument == "--binary"
    ]
    assert binary_paths == list(sandbox.AGENT_BINARY_PATHS)


@pytest.mark.parametrize("auth_mode", [None, "vertex", "openai", "api-key", "oauth"])
def test_apply_policy_only_updates_the_policy(auth_mode):
    """No credential binding is patched in afterwards, for any auth mode.

    The provider's credentials resolve through the rule OpenShell composes
    from its profile, and OpenShell refuses a sandbox policy that binds a
    provider whose profile declares endpoints.
    """
    with (
        mock.patch.object(sandbox, "resolve_endpoints", return_value=["github.com:443:full"]),
        mock.patch.object(sandbox, "_run") as run,
    ):
        sandbox._apply_policy(policy_path=None, auth_mode=auth_mode)

    assert [c.args[0][:3] for c in run.call_args_list] == [["openshell", "policy", "update"]]


def test_apply_policy_sets_the_agent_phase_for_an_encoded_slash_host():
    # --add-endpoint cannot set allow_encoded_slash, and without setup or
    # validate steps no phase switch would ever add it.
    with (
        mock.patch.object(sandbox, "resolve_endpoints", return_value=["github.com:443:full", NPM]),
        mock.patch.object(sandbox, "_run") as run,
        mock.patch.object(sandbox, "apply_phase_policy") as apply_phase,
    ):
        sandbox._apply_policy(policy_path=None)

    assert run.call_args.args[0][:3] == ["openshell", "policy", "update"]
    apply_phase.assert_called_once_with("agent", [])


def test_apply_policy_leaves_the_policy_alone_without_an_encoded_slash_host():
    with (
        mock.patch.object(
            sandbox, "resolve_endpoints", return_value=["github.com:443:full", GOPROXY]
        ),
        mock.patch.object(sandbox, "_run"),
        mock.patch.object(sandbox, "apply_phase_policy") as apply_phase,
    ):
        sandbox._apply_policy(policy_path=None)

    apply_phase.assert_not_called()


class TestCreateBasePolicy:
    def test_passes_the_base_policy_file_and_removes_it(self):
        seen = {}

        def capture(args, **kwargs):
            path = args[args.index("--policy") + 1]
            with open(path) as fh:
                seen["text"] = fh.read()
            seen["path"] = path

        with (
            mock.patch.object(sandbox, "_run", side_effect=capture),
            mock.patch.object(sandbox, "_apply_policy"),
        ):
            sandbox.create()

        assert yaml.safe_load(seen["text"]) == BASE_POLICY
        # The v0.1.x policy schema refuses null fields.
        assert not re.search(r":\s*(null|~)\s*$", seen["text"], re.MULTILINE)
        assert not os.path.exists(seen["path"])

    def test_policy_flag_precedes_the_command_terminator(self, created):
        args = created()
        assert args.index("--policy") < args.index("--")

    def test_policy_file_removed_when_create_fails(self):
        seen = {}

        def fail(args, **kwargs):
            seen["path"] = args[args.index("--policy") + 1]
            raise subprocess.CalledProcessError(1, args)

        with (
            mock.patch.object(sandbox, "_run", side_effect=fail),
            pytest.raises(subprocess.CalledProcessError),
        ):
            sandbox.create()

        assert not os.path.exists(seen["path"])


class TestExistingSandboxKeepsItsAllocation:
    """Resource limits are fixed at creation, so reuse cannot apply new ones."""

    def test_a_reused_sandbox_says_the_request_was_not_applied(self):
        backend = create_backend("openshell", harness=mock.Mock(), memory="8Gi", gpu=1)
        with mock.patch("agentic_ci.backends.openshell.log.info") as logged:
            backend._warn_unapplied_resources()

        warning = logged.call_args.args[0]
        assert "memory=8Gi" in warning and "gpu=1" in warning
        assert "Delete it" in warning

    def test_nothing_is_said_when_nothing_was_requested(self):
        backend = create_backend("openshell", harness=mock.Mock())
        with mock.patch("agentic_ci.backends.openshell.log.info") as logged:
            backend._warn_unapplied_resources()

        logged.assert_not_called()


class TestSandboxProfileResources:
    """A profile's ``resources`` size the sandbox unless the caller passed a value."""

    def _backend(self, resources, **kwargs):
        profile = SandboxProfile(resources=resources)
        with mock.patch("agentic_ci.backends.openshell.log.info") as logged:
            backend = create_backend(
                "openshell", harness=mock.Mock(), sandbox_profile=profile, **kwargs
            )
        return backend, logged

    def test_profile_resources_are_applied(self):
        backend, logged = self._backend(Resources(memory="8Gi", cpu="4", gpu=1))
        assert (backend.memory, backend.cpu, backend.gpu) == ("8Gi", "4", 1)
        logged.assert_called_once_with(
            "Sandbox resources: memory=8Gi (sandbox profile), cpu=4 (sandbox profile), "
            "gpu=1 (sandbox profile)"
        )

    def test_explicit_kwargs_win(self):
        backend, logged = self._backend(Resources(memory="8Gi", cpu="4"), memory="16Gi")
        assert (backend.memory, backend.cpu, backend.gpu) == ("16Gi", "4", None)
        logged.assert_called_once_with(
            "Sandbox resources: memory=16Gi (explicit), cpu=4 (sandbox profile)"
        )

    def test_profile_without_resources_changes_nothing(self):
        backend, logged = self._backend(None, cpu="2")
        assert (backend.memory, backend.cpu, backend.gpu) == (None, "2", None)
        logged.assert_not_called()

    def test_no_profile_logs_nothing(self):
        with mock.patch("agentic_ci.backends.openshell.log.info") as logged:
            backend = create_backend("openshell", harness=mock.Mock(), memory="8Gi")
        assert backend.sandbox_profile is None
        assert backend.memory == "8Gi"
        logged.assert_not_called()

    @pytest.mark.parametrize("empty", ["", 0])
    def test_falsy_explicit_value_does_not_hide_the_profile(self, empty):
        """sandbox.create drops a falsy limit, so it must not count as explicit."""
        backend, logged = self._backend(Resources(memory="8Gi", gpu=1), memory=empty, gpu=empty)
        assert (backend.memory, backend.gpu) == ("8Gi", 1)
        logged.assert_called_once_with(
            "Sandbox resources: memory=8Gi (sandbox profile), gpu=1 (sandbox profile)"
        )

    def test_profile_gpu_zero_is_not_logged_as_applied(self):
        backend, logged = self._backend(Resources(memory="8Gi", gpu=0))
        assert backend.gpu is None
        logged.assert_called_once_with("Sandbox resources: memory=8Gi (sandbox profile)")

    def _setup(self, backend, tmp_path, monkeypatch, *, exists):
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(tmp_path / "state.json"))
        backend.workdir = str(tmp_path)
        backend.harness.auth_mode_for_env.return_value = "vertex"
        backend.harness.name = "claude-code"
        openshell = "agentic_ci.backends.openshell"
        identity = _profile_identity(
            "claude-code", backend.image, "vertex", backend.sandbox_profile
        )
        with (
            mock.patch(f"{openshell}.provider") as provider,
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=exists),
            mock.patch(f"{openshell}.sandbox.create") as create,
            mock.patch(f"{openshell}.sandbox.delete") as delete,
            mock.patch(f"{openshell}.sandbox.upload"),
            # A present, Ready-phase record: reuse proceeds as before.
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={
                    "id": "ready-record",
                    "name": "ci",
                    "workspace": "default",
                    "phase": "Ready",
                },
            ),
            mock.patch(f"{openshell}._load_sandbox_identity", return_value=identity),
            _phase_steps(),
            mock.patch(f"{openshell}.log.info") as logged,
            mock.patch.object(backend, "_run_setup_steps"),
            mock.patch.object(backend, "_upload_sandbox_config"),
        ):
            provider.provider_exists.return_value = exists
            provider.auth_mode.return_value = "vertex"
            # Vertex credentials also reach the sandbox outside the provider,
            # so they have no fingerprint in the sandbox identity.
            provider.credential_fingerprint.return_value = None
            provider.ensure_auth_mode_profile.return_value = False
            provider.provider_env_vars.side_effect = openshell_provider.provider_env_vars
            backend.setup()
        return create, delete, logged

    def test_profile_resources_reach_sandbox_create(self, tmp_path, monkeypatch):
        backend, _ = self._backend(Resources(memory="8Gi", gpu=1))
        create, _, _ = self._setup(backend, tmp_path, monkeypatch, exists=False)
        assert create.call_args.kwargs["memory"] == "8Gi"
        assert create.call_args.kwargs["cpu"] is None
        assert create.call_args.kwargs["gpu"] == 1

    def test_reused_sandbox_does_not_warn_about_profile_resources(self, tmp_path, monkeypatch):
        # The profile hash is part of the identity, so a reused sandbox was
        # created with these resources.
        backend, _ = self._backend(Resources(memory="8Gi", gpu=1))
        create, delete, logged = self._setup(backend, tmp_path, monkeypatch, exists=True)
        create.assert_not_called()
        delete.assert_not_called()
        assert not any("not applied" in c.args[0] for c in logged.call_args_list)

    def test_reused_sandbox_warns_only_about_explicit_resources(self, tmp_path, monkeypatch):
        backend, _ = self._backend(Resources(memory="8Gi", gpu=1), cpu="2")
        create, delete, logged = self._setup(backend, tmp_path, monkeypatch, exists=True)
        create.assert_not_called()
        warnings = [c.args[0] for c in logged.call_args_list if "not applied" in c.args[0]]
        assert len(warnings) == 1
        assert "cpu=2" in warnings[0] and "Delete it" in warnings[0]
        assert "memory" not in warnings[0] and "gpu" not in warnings[0]


def _base(**policy_changes):
    """A deep copy of the fixture with top-level ``.policy`` fields replaced."""
    output = copy.deepcopy(POLICY_GET_BASE)
    output["policy"].update(policy_changes)
    return output


def _all_binaries(policy):
    return [b["path"] for rule in policy["network_policies"].values() for b in rule["binaries"]]


def _phase_rules(policy):
    return {
        name: rule
        for name, rule in policy["network_policies"].items()
        if name.startswith(sandbox.PHASE_RULE_PREFIX)
    }


class TestBuildPhasePolicy:
    def test_adds_one_shim_rule_per_endpoint(self):
        policy = sandbox.build_phase_policy(POLICY_GET_BASE, [NPM, GOPROXY])
        assert _phase_rules(policy) == {
            "agentic_ci_phase_0": {
                "name": "agentic_ci_phase_0",
                "endpoints": [{"host": "registry.npmjs.org", "port": 443, **_NPM_L7}],
                "binaries": [{"path": SHIM}],
            },
            "agentic_ci_phase_1": {
                "name": "agentic_ci_phase_1",
                "endpoints": [{"host": "proxy.golang.org", "port": 443, **_L7_READ_ONLY}],
                "binaries": [{"path": SHIM}],
            },
        }

    def test_every_preset_endpoint_is_an_enforced_l7_read_only_shim_rule(self):
        profile = parse_profile({"egress": sorted(EGRESS_PRESETS)}, source="central").profile
        endpoints = phase_endpoints(profile, "setup")
        policy = sandbox.build_phase_policy(POLICY_GET_BASE, endpoints, park_agent=True)
        rules = list(_phase_rules(policy).values())
        assert len(rules) == len(endpoints) == 11
        for rule, spec in zip(rules, endpoints, strict=True):
            host = spec.split(":")[0]
            l7 = _NPM_L7 if host in ENCODED_SLASH_HOSTS else _L7_READ_ONLY
            assert rule["endpoints"] == [{"host": host, "port": 443, **l7}]
            assert rule["binaries"] == [{"path": SHIM}]

    @pytest.mark.parametrize(
        "twin", ["registry.npmjs.org:443:full", "registry.npmjs.org:443:read-only:rest:audit"]
    )
    def test_a_raw_twin_of_a_preset_host_gets_no_rule_of_its_own(self, twin):
        # Rules are ORed and an audit rule can shadow the preset's, so a twin
        # must not reach the phase policy (agentic_ci_phase_10 would also sort
        # before agentic_ci_phase_4).
        raw = [f"raw{i}.example.com:443:read-only" for i in range(10)]
        profile = parse_profile({"egress": ["npm", *raw, twin]}, source="central").profile
        endpoints = phase_endpoints(profile, "setup")
        assert endpoints == [NPM, *raw]
        policy = sandbox.build_phase_policy(POLICY_GET_BASE, endpoints, park_agent=True)
        npm_rules = [
            rule
            for rule in _phase_rules(policy).values()
            for ep in rule["endpoints"]
            if ep["host"] == "registry.npmjs.org"
        ]
        assert npm_rules == [
            {
                "name": "agentic_ci_phase_0",
                "endpoints": [{"host": "registry.npmjs.org", "port": 443, **_NPM_L7}],
                "binaries": [{"path": SHIM}],
            }
        ]

    def test_returns_the_raw_policy_and_leaves_agent_rules_alone(self):
        policy = sandbox.build_phase_policy(POLICY_GET_BASE, [NPM])
        assert "scope" not in policy and "hash" not in policy
        base_rules = POLICY_GET_BASE["policy"]["network_policies"]
        for name, rule in base_rules.items():
            assert policy["network_policies"][name] == rule
        assert list(policy["network_policies"])[: len(base_rules)] == list(base_rules)

    @pytest.mark.parametrize("park_agent", [False, True])
    def test_encoded_slash_hosts_allow_it_in_shim_and_agent_rules(self, park_agent):
        # policy update --add-endpoint cannot set the option, so an agent rule
        # for the npm host gets it here too; endpoints for one host must agree.
        rules = copy.deepcopy(POLICY_GET_BASE["policy"]["network_policies"])
        agent = sorted(sandbox.AGENT_BINARY_PATHS)[0]
        rules["npm_agent"] = {
            "name": "npm_agent",
            "endpoints": [
                {"host": "Registry.NPMJS.org", "port": 443, **_L7_READ_ONLY},
                {"host": "pypi.org", "port": 443, **_L7_READ_ONLY},
            ],
            "binaries": [{"path": agent}],
        }
        rules["npm_l4"] = {
            "name": "npm_l4",
            "endpoints": [{"host": "registry.npmjs.org", "port": 443, "access": "full"}],
            "binaries": [{"path": agent}],
        }
        policy = sandbox.build_phase_policy(
            _base(network_policies=rules), [NPM, GOPROXY], park_agent=park_agent
        )
        npm_agent = policy["network_policies"]["npm_agent"]["endpoints"]
        assert npm_agent[0]["allow_encoded_slash"] is True
        assert "allow_encoded_slash" not in npm_agent[1]
        assert "allow_encoded_slash" not in policy["network_policies"]["npm_l4"]["endpoints"][0]
        phase = _phase_rules(policy)
        assert phase["agentic_ci_phase_0"]["endpoints"][0]["allow_encoded_slash"] is True
        assert "allow_encoded_slash" not in phase["agentic_ci_phase_1"]["endpoints"][0]

    def test_does_not_modify_its_input(self):
        before = copy.deepcopy(POLICY_GET_BASE)
        sandbox.build_phase_policy(POLICY_GET_BASE, [NPM])
        assert POLICY_GET_BASE == before

    def test_preserves_static_fields(self):
        process = {"run_as_user": "sandbox", "run_as_group": "sandbox"}
        output = _base(process=process)
        policy = sandbox.build_phase_policy(output, [NPM])
        for key in ("version", "filesystem_policy", "landlock"):
            assert policy[key] == POLICY_GET_BASE["policy"][key]
        assert policy["process"] == process
        assert set(policy) == set(output["policy"])

    def test_strips_old_phase_rules(self):
        setup = sandbox.build_phase_policy(POLICY_GET_BASE, [NPM, GOPROXY])
        validate = sandbox.build_phase_policy({"policy": setup}, [GOPROXY])
        assert [r["endpoints"][0]["host"] for r in _phase_rules(validate).values()] == [
            "proxy.golang.org"
        ]
        agent = sandbox.build_phase_policy({"policy": setup}, [])
        assert agent == POLICY_GET_BASE["policy"]

    def test_drops_prefixed_rules_even_when_bound_to_other_binaries(self):
        output = _base()
        output["policy"]["network_policies"]["agentic_ci_phase_7"] = {
            "name": "agentic_ci_phase_7",
            "endpoints": [{"host": "example.com", "port": 443, "access": "full"}],
            "binaries": [{"path": SHIM}, {"path": "/usr/local/bin/codex"}],
        }
        policy = sandbox.build_phase_policy(output, [])
        assert policy == POLICY_GET_BASE["policy"]

    def test_strips_the_shim_from_every_rule(self):
        output = _base()
        rules = output["policy"]["network_policies"]
        rules["allow_pypi_org_443"]["binaries"].append({"path": SHIM})
        rules["shim_only"] = {
            "name": "shim_only",
            "endpoints": [{"host": "example.com", "port": 443, "access": "full"}],
            "binaries": [{"path": SHIM}],
        }
        policy = sandbox.build_phase_policy(output, [])
        assert SHIM not in _all_binaries(policy)
        assert "shim_only" not in policy["network_policies"]
        assert (
            policy["network_policies"]["allow_pypi_org_443"]
            == POLICY_GET_BASE["policy"]["network_policies"]["allow_pypi_org_443"]
        )

    def test_never_leaves_a_rule_with_empty_binaries(self):
        output = _base()
        rules = output["policy"]["network_policies"]
        rules["shim_twice"] = {
            "name": "shim_twice",
            "endpoints": [{"host": "example.com", "port": 443, "access": "full"}],
            "binaries": [{"path": SHIM}, {"path": SHIM}],
        }
        policy = sandbox.build_phase_policy(output, [NPM])
        assert "shim_twice" not in policy["network_policies"]
        for rule in policy["network_policies"].values():
            assert rule["binaries"]

    def test_leaves_a_rule_that_already_allowed_any_binary(self):
        output = _base()
        any_binary = {
            "name": "any_binary",
            "endpoints": [{"host": "example.com", "port": 443, "access": "full"}],
            "binaries": [],
        }
        output["policy"]["network_policies"]["any_binary"] = any_binary
        policy = sandbox.build_phase_policy(output, [])
        assert policy["network_policies"]["any_binary"] == any_binary

    def test_preserves_credential_bindings(self):
        output = _base()
        output["policy"]["network_policies"]["allow_oauth2_googleapis_com_443"] = {
            "name": "allow_oauth2_googleapis_com_443",
            "endpoints": [{"host": "oauth2.googleapis.com", "port": 443, "access": "read-write"}],
            "binaries": [{"path": "/usr/local/bin/claude"}],
        }
        bound = {"policy": _with_credential_binding(output)}
        policy = sandbox.build_phase_policy(bound, [NPM])
        endpoint = policy["network_policies"]["allow_oauth2_googleapis_com_443"]["endpoints"][0]
        assert endpoint["credential_binding"] == {"provider": PROVIDER_NAME}
        assert endpoint["allow_uninspected_credentials"] is True
        back = sandbox.build_phase_policy({"policy": policy}, [])
        assert back == bound["policy"]

    def test_is_idempotent(self):
        once = sandbox.build_phase_policy(POLICY_GET_BASE, [NPM, GOPROXY])
        twice = sandbox.build_phase_policy({"policy": once}, [NPM, GOPROXY])
        assert twice == once

    def test_shim_phases_park_every_agent_binary(self):
        policy = sandbox.build_phase_policy(POLICY_GET_BASE, [NPM], park_agent=True)
        base_rules = POLICY_GET_BASE["policy"]["network_policies"]
        for name, rule in base_rules.items():
            parked = policy["network_policies"][name]
            assert parked["binaries"] == [{"path": PARKED + b["path"]} for b in rule["binaries"]]
            assert {k: v for k, v in parked.items() if k != "binaries"} == {
                k: v for k, v in rule.items() if k != "binaries"
            }
        assert not set(_all_binaries(policy)) & set(sandbox.AGENT_BINARY_PATHS)
        assert _phase_rules(policy)["agentic_ci_phase_0"]["binaries"] == [{"path": SHIM}]

    def test_agent_phase_restores_parked_binaries(self):
        setup = sandbox.build_phase_policy(POLICY_GET_BASE, [NPM], park_agent=True)
        validate = sandbox.build_phase_policy({"policy": setup}, [GOPROXY], park_agent=True)
        assert validate == sandbox.build_phase_policy(POLICY_GET_BASE, [GOPROXY], park_agent=True)
        assert sandbox.build_phase_policy({"policy": validate}, []) == POLICY_GET_BASE["policy"]

    def test_parking_keeps_other_binaries_and_never_duplicates(self):
        output = _base()
        rules = output["policy"]["network_policies"]
        rules["mixed"] = {
            "name": "mixed",
            "endpoints": [{"host": "example.com", "port": 443, "access": "full"}],
            "binaries": [
                {"path": "/usr/bin/git"},
                {"path": "/usr/local/bin/codex"},
                {"path": PARKED + "/usr/local/bin/codex"},
            ],
        }
        parked = sandbox.build_phase_policy(output, [], park_agent=True)
        assert parked["network_policies"]["mixed"]["binaries"] == [
            {"path": "/usr/bin/git"},
            {"path": PARKED + "/usr/local/bin/codex"},
        ]
        restored = sandbox.build_phase_policy({"policy": parked}, [])
        assert restored["network_policies"]["mixed"]["binaries"] == [
            {"path": "/usr/bin/git"},
            {"path": "/usr/local/bin/codex"},
        ]

    def test_parking_preserves_credential_bindings(self):
        output = _base()
        output["policy"]["network_policies"]["allow_oauth2_googleapis_com_443"] = {
            "name": "allow_oauth2_googleapis_com_443",
            "endpoints": [{"host": "oauth2.googleapis.com", "port": 443, "access": "read-write"}],
            "binaries": [{"path": "/usr/local/bin/claude"}],
        }
        bound = _with_credential_binding(output)
        setup = sandbox.build_phase_policy({"policy": bound}, [NPM], park_agent=True)
        rule = setup["network_policies"]["allow_oauth2_googleapis_com_443"]
        assert (
            rule["endpoints"]
            == bound["network_policies"]["allow_oauth2_googleapis_com_443"]["endpoints"]
        )
        assert rule["binaries"] == [{"path": PARKED + "/usr/local/bin/claude"}]
        assert sandbox.build_phase_policy({"policy": setup}, []) == bound

    def test_parked_prefix_can_never_be_an_executable(self):
        assert PARKED.startswith("/proc/")
        assert all(not p.startswith(PARKED) for p in sandbox.AGENT_BINARY_PATHS)

    def test_provider_rules_are_not_sent_back(self):
        output = _base()
        output["policy"]["network_policies"]["_provider_ci_openai"] = {
            "name": "_provider_ci_openai",
            "endpoints": [{"host": "api.openai.com", "port": 443}],
            "binaries": [{"path": "/usr/bin/curl"}],
        }
        for park in (False, True):
            policy = sandbox.build_phase_policy(output, [NPM], park_agent=park)
            assert not any(n.startswith("_provider_") for n in policy["network_policies"])

    def test_order_is_deterministic_and_endpoints_deduplicated(self):
        first = sandbox.build_phase_policy(POLICY_GET_BASE, [GOPROXY, NPM, GOPROXY])
        second = sandbox.build_phase_policy(POLICY_GET_BASE, [GOPROXY, NPM])
        assert first == second
        assert list(first["network_policies"]) == list(second["network_policies"])
        assert [r["endpoints"][0]["host"] for r in _phase_rules(first).values()] == [
            "proxy.golang.org",
            "registry.npmjs.org",
        ]
        assert yaml.safe_dump(first) == yaml.safe_dump(second)

    def test_endpoint_options(self):
        policy = sandbox.build_phase_policy(
            POLICY_GET_BASE,
            [
                "api.example.com:8443:read-write:rest:enforce:"
                "allowed-ip=10.0.0.0/8,allowed-ip=10.0.0.0/8,allowed-ip=192.168.1.1",
                "*.example.com:443:full:websocket",
            ],
        )
        endpoints = [r["endpoints"][0] for r in _phase_rules(policy).values()]
        assert endpoints == [
            {
                "host": "api.example.com",
                "port": 8443,
                "access": "read-write",
                "protocol": "rest",
                "enforcement": "enforce",
                "allowed_ips": ["10.0.0.0/8", "192.168.1.1"],
            },
            {"host": "*.example.com", "port": 443, "access": "full", "protocol": "websocket"},
        ]

    @pytest.mark.parametrize(
        "endpoint",
        [
            "api.example.com:443:read-write:::allow-uninspected-credentials",
            "api.example.com:443:read-write:rest::request-body-credential-rewrite",
            "api.example.com:443:full:websocket::allowed-ip=10.0.0.1,websocket-credential-rewrite",
        ],
    )
    def test_credential_options_are_never_given_to_the_shim(self, endpoint):
        with pytest.raises(ValueError, match="phase endpoint 0 has a credential option") as exc:
            sandbox.build_phase_policy(POLICY_GET_BASE, [endpoint])
        assert "api.example.com" not in str(exc.value)

    def test_endpoint_grammar_matches_the_profile_validator(self):
        cases = [
            "registry.npmjs.org:443:read-only",
            "registry.npmjs.org:443:read-only:::",
            "registry.npmjs.org:443:read-only:::allowed-ip=10.0.0.1",
            "registry.npmjs.org:443:read-only:::allowed-ip=example",
            "registry.npmjs.org:443:read-only:rest",
            "registry.npmjs.org:443:read-only::audit",
            "registry.npmjs.org:65536:read-only",
            "*.example.com:443:full",
            "bad host:443:full",
        ]
        for case in cases:
            try:
                sandbox.build_phase_policy(POLICY_GET_BASE, [case])
                accepted = True
            except ValueError:
                accepted = False
            assert accepted == is_raw_endpoint(case), case

    @pytest.mark.parametrize(
        "endpoint",
        [
            "registry.npmjs.org",
            "registry.npmjs.org:443",
            "registry.npmjs.org:0:read-only",
            "registry.npmjs.org:https:read-only",
            "registry.npmjs.org:\u0664\u0664\u0663:read-only",
            "registry.npmjs.org:443:write",
            "registry.npmjs.org:443:read-only:tcp",
            "registry.npmjs.org:443:read-only::enforce",
            "registry.npmjs.org:443:read-only:rest:strict",
            "registry.npmjs.org:443:read-only:::bogus-option",
            "registry.npmjs.org:443:read-only:::allowed-ip=",
            "registry.npmjs.org:443:read-only:::allowed-ip=not-an-ip",
            "registry.npmjs.org:443:read-only:::",
            "-rf:443:read-only",
            "registry.npmjs.org :443:read-only",
            ":443:read-only",
            "a:443:read-only:rest:enforce:allow-uninspected-credentials:extra",
        ],
    )
    def test_rejects_malformed_endpoints_without_echoing_them(self, endpoint):
        with pytest.raises(ValueError, match="phase endpoint 1 ") as excinfo:
            sandbox.build_phase_policy(POLICY_GET_BASE, [NPM, endpoint])
        assert endpoint not in str(excinfo.value)

    @pytest.mark.parametrize(
        ("output", "missing"),
        [
            ({}, "'policy' object"),
            ({"policy": None}, "'policy' object"),
            ([], "'policy' object"),
            ({"policy": {"version": 1, "filesystem_policy": {"secret": "x"}}}, "network_policies"),
            ({"policy": {"network_policies": []}}, "network_policies"),
        ],
    )
    def test_missing_policy_or_rules_raise_without_content(self, output, missing):
        with pytest.raises(ValueError, match=missing) as excinfo:
            sandbox.build_phase_policy(output, [NPM])
        assert "secret" not in str(excinfo.value)


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class _FakeOpenShell:
    """Stands in for ``sandbox._run``: answers ``policy get`` and records ``policy set``."""

    def __init__(self, get=None, set_rc=0, set_stderr=""):
        self.get = get if get is not None else _completed(stdout=json.dumps(POLICY_GET_BASE))
        self.set_rc = set_rc
        self.set_stderr = set_stderr
        self.calls = []
        self.applied = None
        self.policy_file = None

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if args[:3] == ["openshell", "policy", "get"]:
            return self.get
        if args[:3] == ["openshell", "policy", "set"]:
            self.policy_file = args[args.index("--policy") + 1]
            with open(self.policy_file) as fh:
                self.applied = yaml.safe_load(fh)
            return _completed(self.set_rc, stderr=self.set_stderr)
        raise AssertionError(f"unexpected command {args}")


class TestApplyPhasePolicy:
    @pytest.mark.parametrize("command", ["get", "set"])
    def test_gateway_timeout_fails_closed_and_cleans_up(self, command):
        fake = _FakeOpenShell()
        kwargs_seen = {}

        def run(args, **kwargs):
            if args[:3] == ["openshell", "policy", command]:
                kwargs_seen.update(kwargs)
                if command == "set":
                    fake.policy_file = args[args.index("--policy") + 1]
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return fake(args, **kwargs)

        with mock.patch.object(sandbox, "_run", run):
            with pytest.raises(RuntimeError, match=f"policy {command} timed out") as err:
                sandbox.apply_phase_policy("setup", [NPM])

        assert kwargs_seen["timeout"] > 0
        assert "openshell" not in str(err.value).split(":")[0]
        if command == "set":
            assert not os.path.exists(fake.policy_file)

    def test_gets_the_base_policy_and_sets_the_whole_object(self):
        fake = _FakeOpenShell()
        with mock.patch.object(sandbox, "_run", fake):
            sandbox.apply_phase_policy("setup", [NPM])

        assert fake.calls[0] == [
            "openshell",
            "policy",
            "get",
            "--base",
            "-o",
            "json",
            sandbox.SANDBOX_NAME,
        ]
        assert fake.calls[1] == [
            "openshell",
            "policy",
            "set",
            "--wait",
            "--policy",
            fake.policy_file,
            sandbox.SANDBOX_NAME,
        ]
        assert len(fake.calls) == 2
        assert fake.applied == sandbox.build_phase_policy(POLICY_GET_BASE, [NPM], park_agent=True)
        assert not os.path.exists(fake.policy_file)

    def test_never_uses_policy_update(self):
        fake = _FakeOpenShell()
        with mock.patch.object(sandbox, "_run", fake):
            sandbox.apply_phase_policy("validate", [NPM])
        assert not any("update" in call for call in fake.calls)

    def test_agent_phase_strips_shim_rules(self):
        setup = sandbox.build_phase_policy(POLICY_GET_BASE, [NPM], park_agent=True)
        fake = _FakeOpenShell(get=_completed(stdout=json.dumps({"policy": setup})))
        with mock.patch.object(sandbox, "_run", fake):
            sandbox.apply_phase_policy("agent", [])
        assert fake.applied == POLICY_GET_BASE["policy"]

    def test_unchanged_policy_is_not_set(self):
        fake = _FakeOpenShell()
        with mock.patch.object(sandbox, "_run", fake):
            sandbox.apply_phase_policy("agent", [])
        assert len(fake.calls) == 1

    @pytest.mark.parametrize("phase", ["setup", "validate"])
    def test_repeating_a_shim_phase_is_not_set(self, phase):
        current = sandbox.build_phase_policy(POLICY_GET_BASE, [NPM], park_agent=True)
        fake = _FakeOpenShell(get=_completed(stdout=json.dumps({"policy": current})))
        with mock.patch.object(sandbox, "_run", fake):
            sandbox.apply_phase_policy(phase, [NPM])
        assert len(fake.calls) == 1

    def test_logs_the_number_of_distinct_endpoints(self, capsys):
        fake = _FakeOpenShell()
        with mock.patch.object(sandbox, "_run", fake):
            sandbox.apply_phase_policy("setup", [NPM, GOPROXY, NPM])
        assert "2 setup-shim endpoint(s) open" in capsys.readouterr().out

    def test_agent_phase_takes_no_endpoints(self):
        with (
            mock.patch.object(sandbox, "_run") as run,
            pytest.raises(ValueError, match="agent phase"),
        ):
            sandbox.apply_phase_policy("agent", [NPM])
        run.assert_not_called()

    def test_unknown_phase(self):
        with (
            mock.patch.object(sandbox, "_run") as run,
            pytest.raises(ValueError, match="phase must be one of"),
        ):
            sandbox.apply_phase_policy("install", [])
        run.assert_not_called()

    def test_set_failure_raises_without_stderr_and_removes_the_file(self, capsys):
        stderr = "filesystem policy cannot be removed; token=sk-live-secret"
        fake = _FakeOpenShell(set_rc=1, set_stderr=stderr)
        with (
            mock.patch.object(sandbox, "_run", fake),
            pytest.raises(RuntimeError) as excinfo,
        ):
            sandbox.apply_phase_policy("setup", [NPM])
        message = str(excinfo.value)
        assert "policy set" in message and "status 1" in message
        assert "sk-live-secret" not in message and "filesystem" not in message
        assert not os.path.exists(fake.policy_file)
        assert "sk-live-secret" in capsys.readouterr().out  # logged for the job log

    def test_temp_file_is_removed_when_the_command_raises(self):
        seen = {}

        def run(args, **kwargs):
            if args[2] == "get":
                return _completed(stdout=json.dumps(POLICY_GET_BASE))
            seen["file"] = args[args.index("--policy") + 1]
            raise OSError("openshell vanished")

        with mock.patch.object(sandbox, "_run", run), pytest.raises(OSError):
            sandbox.apply_phase_policy("setup", [NPM])
        assert seen["file"] and not os.path.exists(seen["file"])

    def test_get_failure_raises_without_stderr(self, capsys):
        fake = _FakeOpenShell(get=_completed(2, stderr="permission denied: secret-detail"))
        with (
            mock.patch.object(sandbox, "_run", fake),
            pytest.raises(RuntimeError) as excinfo,
        ):
            sandbox.apply_phase_policy("setup", [NPM])
        assert "policy get" in str(excinfo.value) and "status 2" in str(excinfo.value)
        assert "secret-detail" not in str(excinfo.value)
        assert len(fake.calls) == 1
        assert "secret-detail" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "stdout", ["not json {secret}", json.dumps({"scope": "sandbox"}), json.dumps([1])]
    )
    def test_unusable_get_output_names_only_the_class(self, stdout):
        fake = _FakeOpenShell(get=_completed(stdout=stdout))
        with (
            mock.patch.object(sandbox, "_run", fake),
            pytest.raises(RuntimeError) as excinfo,
        ):
            sandbox.apply_phase_policy("setup", [NPM])
        message = str(excinfo.value)
        assert "Error)" in message
        assert "secret" not in message and "scope" not in message
        assert len(fake.calls) == 1

    def test_credential_bindings_survive_a_phase_round_trip(self):
        output = _base()
        output["policy"]["network_policies"]["gcp"] = {
            "name": "gcp",
            "endpoints": [{"host": "aiplatform.googleapis.com", "port": 443}],
            "binaries": [{"path": "/usr/local/bin/claude"}],
        }
        bound = _with_credential_binding(output)
        state = {"policy": bound}

        def run(args, **kwargs):
            if args[2] == "get":
                return _completed(stdout=json.dumps(state))
            with open(args[args.index("--policy") + 1]) as fh:
                state["policy"] = yaml.safe_load(fh)
            return _completed()

        with mock.patch.object(sandbox, "_run", run):
            sandbox.apply_phase_policy("setup", [NPM])
            sandbox.apply_phase_policy("agent", [])
        assert state["policy"] == bound


class TestCreatePassesProfileToPolicy:
    def _apply(self, **kwargs):
        with (
            mock.patch.object(sandbox, "resolve_endpoints", return_value=["a:443:full"]) as resolve,
            mock.patch.object(sandbox, "_run") as run,
        ):
            sandbox.create(image="img", auth_mode="openai", workdir="/w", **kwargs)
        return resolve, run

    def test_profile_reaches_resolve_endpoints(self):
        profile = SandboxProfile(egress=("npm",))
        resolve, _ = self._apply(profile=profile)
        assert resolve.call_args.kwargs["profile"] is profile

    def test_argv_without_a_profile_is_unchanged(self, tmp_path, capsys):
        """No profile: the exact ``openshell`` argv before profiles, plus the base policy."""
        with mock.patch.object(sandbox, "_run") as run:
            sandbox.create(image="img", auth_mode="openai", workdir=str(tmp_path), otel_port=4318)
        binaries = []
        for path in (
            "/usr/local/bin/claude",
            "/usr/local/sbin/claude",
            "/usr/local/bin/opencode",
            "/usr/local/sbin/opencode",
            "/usr/local/bin/codex",
            "/usr/local/sbin/codex",
        ):
            binaries += ["--binary", path]
        endpoints = []
        for endpoint in (
            "github.com:443:full",
            "*.github.com:443:full",
            "gitlab.com:443:full",
            "*.gitlab.com:443:full",
            "pypi.org:443:read-only",
            "files.pythonhosted.org:443:read-only",
            "api.openai.com:443:read-write:::allow-uninspected-credentials",
            "chatgpt.com:443:read-write",
            "host.openshell.internal:4318:read-write",
        ):
            endpoints += ["--add-endpoint", endpoint]
        calls = [c.args[0] for c in run.call_args_list]
        assert [_without_policy_flag(calls[0]), *calls[1:]] == [
            [
                "openshell",
                "sandbox",
                "create",
                "--name",
                "ci",
                "--no-tty",
                "--no-auto-providers",
                "--provider",
                PROVIDER_NAME,
                "--from",
                "img",
                "--detach",
                "--",
                "sleep",
                "infinity",
            ],
            ["openshell", "policy", "update", "--wait", *binaries, *endpoints, "ci"],
        ]
        assert "Policy source: built-in default" in capsys.readouterr().out

    def test_agent_presets_reach_policy_update(self, tmp_path):
        profile = parse_profile({"egress": ["npm"]}, source="central").profile
        with (
            mock.patch.object(sandbox, "_run") as run,
            mock.patch.object(sandbox, "apply_phase_policy") as apply_phase,
        ):
            sandbox.create(workdir=str(tmp_path), auth_mode="openai", profile=profile)
        update = run.call_args_list[-1].args[0]
        endpoints = [update[i + 1] for i, a in enumerate(update) if a == "--add-endpoint"]
        assert NPM in endpoints
        # The npm host needs allow_encoded_slash, which only policy set can add.
        apply_phase.assert_called_once_with("agent", [])
        binaries = [update[i + 1] for i, a in enumerate(update) if a == "--binary"]
        assert binaries == list(sandbox.AGENT_BINARY_PATHS)
        assert SHIM not in update

    def test_pypi_preset_replaces_the_l4_default_in_policy_update(self, tmp_path):
        profile = parse_profile({"egress": ["pypi"]}, source="central").profile
        with (
            mock.patch.object(sandbox, "_run") as run,
        ):
            sandbox.create(workdir=str(tmp_path), auth_mode="openai", profile=profile)
        update = run.call_args_list[-1].args[0]
        endpoints = [update[i + 1] for i, a in enumerate(update) if a == "--add-endpoint"]
        pypi = [
            ep for ep in endpoints if ep.split(":")[0] in {"pypi.org", "files.pythonhosted.org"}
        ]
        assert pypi == [
            "pypi.org:443:read-only:rest:enforce",
            "files.pythonhosted.org:443:read-only:rest:enforce",
        ]


class TestSetEgressPhase:
    PROFILE = SandboxProfile(egress=("npm",))

    def _backend(self, profile, auth_mode="openai", main=MAIN):
        harness = mock.Mock()
        harness.auth_mode_for_env.return_value = auth_mode
        backend = create_backend("openshell", harness=harness, sandbox_profile=profile)
        backend._main_process = main
        return backend

    @pytest.mark.parametrize("phase", ["setup", "validate", "agent"])
    def test_no_op_without_a_profile(self, phase):
        backend = self._backend(None, main=None)
        with _phase_steps() as steps:
            backend._set_egress_phase(phase)
        # No kill, no detach or attach, no policy change.
        assert steps.mock_calls == []

    @pytest.mark.parametrize("phase", ["setup", "validate"])
    def test_shim_phases_open_the_profile_endpoints(self, phase):
        profile = parse_profile(
            {"egress": ["npm", "internal.example.com:443:read-only"]}, source="central"
        ).profile
        backend = self._backend(profile)
        with _phase_steps() as steps:
            backend._set_egress_phase(phase)
        steps.apply_phase_policy.assert_called_once_with(
            phase, [NPM, "internal.example.com:443:read-only"]
        )

    @pytest.mark.parametrize(
        ("auth_mode", "env_vars"),
        [
            ("openai", ("OPENAI_API_KEY",)),
            ("api-key", ("ANTHROPIC_API_KEY",)),
            ("vertex", ("GOOGLE_VERTEX_AI_SERVICE_ACCOUNT_TOKEN", "GOOGLE_VERTEX_AI_TOKEN")),
        ],
    )
    @pytest.mark.parametrize("phase", ["setup", "validate"])
    def test_shim_phase_kills_leftovers_then_detaches_before_the_policy(
        self, phase, auth_mode, env_vars
    ):
        # Vertex too: its profile declares the aiplatform hosts, so OpenShell
        # composes a rule for the agent binaries that parking cannot touch.
        backend = self._backend(self.PROFILE, auth_mode)
        with _phase_steps() as steps:
            backend._set_egress_phase(phase)
        assert steps.mock_calls == [
            mock.call.stop_leftover_processes(MAIN, phase),
            mock.call.provider_env_state(env_vars),
            mock.call.detach_provider(phase),
            mock.call.apply_phase_policy(phase, [NPM]),
            mock.call.wait_for_provider_env(env_vars, attached=False, phase=phase),
        ]

    @pytest.mark.parametrize("seen", ["DETACHED", None])
    @pytest.mark.parametrize("phase", ["setup", "validate"])
    def test_a_provider_not_seen_attached_is_attached_before_the_detach(self, phase, seen):
        # A DETACHED probe with no ATTACHED before it proves nothing (setup
        # straight to validate, or a probe that cannot see the placeholder).
        backend = self._backend(self.PROFILE)
        with _phase_steps() as steps:
            steps.provider_env_state.return_value = seen
            backend._set_egress_phase(phase)
        assert steps.mock_calls == [
            mock.call.stop_leftover_processes(MAIN, phase),
            mock.call.provider_env_state(("OPENAI_API_KEY",)),
            mock.call.attach_provider(phase),
            mock.call.wait_for_provider_env(("OPENAI_API_KEY",), attached=True, phase=phase),
            mock.call.detach_provider(phase),
            mock.call.apply_phase_policy(phase, [NPM]),
            mock.call.wait_for_provider_env(("OPENAI_API_KEY",), attached=False, phase=phase),
        ]

    def test_a_provider_never_seen_attached_fails_closed(self):
        backend = self._backend(self.PROFILE)
        with _phase_steps() as steps:
            steps.provider_env_state.return_value = "DETACHED"
            steps.wait_for_provider_env.side_effect = RuntimeError("not confirmed")
            with pytest.raises(RuntimeError, match="not confirmed"):
                backend._set_egress_phase("setup")
        steps.detach_provider.assert_not_called()
        steps.apply_phase_policy.assert_not_called()

    @pytest.mark.parametrize(
        ("auth_mode", "env_vars"),
        [
            ("openai", ("OPENAI_API_KEY",)),
            ("api-key", ("ANTHROPIC_API_KEY",)),
            ("vertex", ("GOOGLE_VERTEX_AI_SERVICE_ACCOUNT_TOKEN", "GOOGLE_VERTEX_AI_TOKEN")),
        ],
    )
    def test_agent_phase_restores_the_policy_then_reattaches(self, auth_mode, env_vars):
        backend = self._backend(self.PROFILE, auth_mode)
        with _phase_steps() as steps:
            backend._set_egress_phase("agent")
        assert steps.mock_calls == [
            mock.call.stop_leftover_processes(MAIN, "agent"),
            mock.call.apply_phase_policy("agent", []),
            mock.call.attach_provider("agent"),
            mock.call.wait_for_provider_env(env_vars, attached=True, phase="agent"),
        ]

    @pytest.mark.parametrize("phase", ["setup", "validate", "agent"])
    def test_no_provider_means_no_detach(self, phase):
        auth_mode = "oauth"
        backend = self._backend(self.PROFILE, auth_mode)
        with _phase_steps() as steps:
            backend._set_egress_phase(phase)
        assert steps.mock_calls == [
            mock.call.stop_leftover_processes(MAIN, phase),
            mock.call.apply_phase_policy(phase, [] if phase == "agent" else [NPM]),
        ]

    @pytest.mark.parametrize("phase", ["setup", "validate", "agent"])
    def test_a_failed_kill_stops_the_switch(self, phase):
        backend = self._backend(self.PROFILE)
        with _phase_steps() as steps:
            steps.stop_leftover_processes.side_effect = RuntimeError("1 still running")
            with pytest.raises(RuntimeError, match="1 still running"):
                backend._set_egress_phase(phase)
        assert steps.mock_calls == [mock.call.stop_leftover_processes(MAIN, phase)]

    def test_a_failed_detach_leaves_the_shim_closed(self):
        backend = self._backend(self.PROFILE)
        with _phase_steps() as steps:
            steps.detach_provider.side_effect = RuntimeError("detach failed")
            with pytest.raises(RuntimeError, match="detach failed"):
                backend._set_egress_phase("setup")
        steps.apply_phase_policy.assert_not_called()

    def test_an_unconfirmed_detach_fails_the_switch(self):
        backend = self._backend(self.PROFILE)
        with _phase_steps() as steps:
            steps.wait_for_provider_env.side_effect = RuntimeError("not confirmed")
            with pytest.raises(RuntimeError, match="not confirmed"):
                backend._set_egress_phase("validate")

    def test_an_unknown_phase_does_nothing(self):
        backend = self._backend(self.PROFILE)
        with _phase_steps() as steps, pytest.raises(ValueError):
            backend._set_egress_phase("install")
        assert steps.mock_calls == []

    def test_the_main_process_comes_from_the_saved_identity(self, tmp_path, monkeypatch):
        state = tmp_path / "state.json"
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(state))
        other = sandbox.MainProcess(pid=7, start_time=42)
        state.write_text(
            json.dumps(_profile_identity("Codex", None, "openai", self.PROFILE, main=other))
        )
        backend = self._backend(self.PROFILE, main=None)
        with _phase_steps() as steps:
            backend._set_egress_phase("setup")
        steps.stop_leftover_processes.assert_called_once_with(other, "setup")

    @pytest.mark.parametrize(
        "record", [None, {}, {"pid": "19", "start_time": 1}, {"pid": 0, "start_time": 1}]
    )
    def test_no_recorded_main_process_fails_closed(self, tmp_path, monkeypatch, record):
        state = tmp_path / "state.json"
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(state))
        identity = _profile_identity("Codex", None, "openai", self.PROFILE, main=None)
        if record is not None:
            identity["main_process"] = record
        state.write_text(json.dumps(identity))
        backend = self._backend(self.PROFILE, main=None)
        with _phase_steps() as steps, pytest.raises(RuntimeError, match="main process"):
            backend._set_egress_phase("validate")
        assert steps.mock_calls == []


class TestSandboxIdentityProfileHash:
    # The id the pre-delete capture returns; the reclaim receives it verbatim.
    _CAPTURED_ID = "captured-sandbox-id-01"
    # The record the harness returns by default: present, and not mid-deletion.
    _READY_RECORD = {"id": _CAPTURED_ID, "name": "ci", "workspace": "default", "phase": "Ready"}

    def test_identity_without_a_profile_is_unchanged(self):
        assert openshell_backend._sandbox_identity("Codex", "img", "openai") == {
            "auth_mode": "openai",
            "harness": "Codex",
            "image": "img",
        }
        assert openshell_backend._sandbox_identity(
            "Codex", "img", "openai", None
        ) == openshell_backend._sandbox_identity("Codex", "img", "openai")

    def test_identity_includes_the_profile_hash(self):
        profile = SandboxProfile(egress=("npm",))
        identity = openshell_backend._sandbox_identity("Codex", "img", "openai", profile=profile)
        assert identity == {
            "auth_mode": "openai",
            "harness": "Codex",
            "image": "img",
            "profile_hash": profile_hash(profile),
        }

    def _setup(
        self,
        backend,
        tmp_path,
        monkeypatch,
        *,
        exists,
        saved,
        configure=None,
        is_running=True,
        config_current=True,
        gateway_stop_return=True,
        port_listening=True,
    ):
        state = tmp_path / "state.json"
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(state))
        if saved is not None:
            state.write_text(json.dumps(saved, sort_keys=True) + "\n")
        backend.workdir = str(tmp_path)
        backend.harness.auth_mode_for_env.return_value = "openai"
        backend.harness.name = "Codex"
        openshell = "agentic_ci.backends.openshell"
        with (
            mock.patch(f"{openshell}.provider") as provider,
            mock.patch(f"{openshell}.gateway.is_running", return_value=True) as gateway_is_running,
            mock.patch(f"{openshell}.gateway._port_listening", return_value=port_listening),
            mock.patch(f"{openshell}.gateway.config_is_current", return_value=config_current),
            mock.patch(
                f"{openshell}.gateway.stop", return_value=gateway_stop_return
            ) as gateway_stop,
            mock.patch(f"{openshell}.gateway.start") as gateway_start,
            mock.patch(f"{openshell}.sandbox.exists", return_value=exists),
            mock.patch(f"{openshell}.sandbox.create") as create,
            mock.patch(f"{openshell}.sandbox.delete") as delete,
            mock.patch(
                f"{openshell}.sandbox.record", return_value=dict(self._READY_RECORD)
            ) as record,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers", return_value=[]
            ) as reclaim,
            mock.patch(f"{openshell}.sandbox.upload"),
            _phase_steps() as steps,
            mock.patch.object(backend, "_run_setup_steps") as setup_steps,
            mock.patch.object(backend, "_upload_sandbox_config"),
            # Not attached: these tests check the phase switches and identity.
            mock.patch.object(backend, "_write_environment"),
        ):
            steps.attach_mock(setup_steps, "run_setup_steps")
            steps.attach_mock(create, "create")
            steps.attach_mock(delete, "delete")
            steps.attach_mock(record, "record")
            steps.attach_mock(reclaim, "reclaim")
            steps.attach_mock(gateway_stop, "gateway_stop")
            steps.attach_mock(gateway_start, "gateway_start")
            # Stashed here (not after the with-block) so recovery-path tests
            # can assert on them even when setup() raises.
            self.steps = steps
            self.gateway_stop = gateway_stop
            self.gateway_start = gateway_start
            self.record = record
            self.provider = provider
            provider.provider_exists.return_value = exists
            provider.auth_mode.return_value = "openai"
            provider.requires_provider.return_value = True
            provider.credential_fingerprint.return_value = None
            provider.ensure_auth_mode_profile.return_value = False
            provider.provider_env_vars.side_effect = openshell_provider.provider_env_vars
            if isinstance(is_running, list):
                gateway_is_running.side_effect = is_running
            else:
                gateway_is_running.return_value = is_running
            if configure is not None:
                configure(steps)
            backend.setup()
        self.apply_phase = steps.apply_phase_policy
        self.steps = steps
        return create, delete, state

    def test_saved_identity_file_without_a_profile_is_unchanged(self, tmp_path, monkeypatch):
        backend = create_backend("openshell", harness=mock.Mock())
        create, _, state = self._setup(backend, tmp_path, monkeypatch, exists=False, saved=None)
        assert "profile" not in create.call_args.kwargs
        assert state.read_text() == '{"auth_mode": "openai", "harness": "Codex", "image": null}\n'

    def test_create_gets_the_profile_and_the_identity_records_it(self, tmp_path, monkeypatch):
        profile = SandboxProfile(egress=("npm",))
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=profile)
        create, _, state = self._setup(backend, tmp_path, monkeypatch, exists=False, saved=None)
        assert create.call_args.kwargs["profile"] is profile
        assert json.loads(state.read_text())["profile_hash"] == profile_hash(profile)

    def test_a_changed_profile_recreates_the_sandbox(self, tmp_path, monkeypatch):
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)
        create, delete, _ = self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved)
        delete.assert_called_once_with()
        create.assert_called_once()
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()

    def test_the_same_profile_reuses_the_sandbox(self, tmp_path, monkeypatch):
        profile = SandboxProfile(egress=("npm",))
        saved = _profile_identity("Codex", None, "openai", profile)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=profile)
        create, delete, _ = self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved)
        delete.assert_not_called()
        create.assert_not_called()
        # A run that stopped in the setup or validate phase must not leave the
        # shim's rules live (or the agent's parked), its processes running or
        # the provider detached for the next agent.
        assert self.steps.mock_calls == [
            mock.call.record(),
            mock.call.stop_leftover_processes(MAIN, "agent"),
            mock.call.apply_phase_policy("agent", []),
            mock.call.attach_provider("agent"),
            mock.call.wait_for_provider_env(("OPENAI_API_KEY",), attached=True, phase="agent"),
        ]

    def test_a_profile_sandbox_without_a_recorded_main_process_is_recreated(
        self, tmp_path, monkeypatch, capsys
    ):
        profile = SandboxProfile(egress=("npm",))
        saved = _profile_identity("Codex", None, "openai", profile, main=None)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=profile)
        create, delete, state = self._setup(
            backend, tmp_path, monkeypatch, exists=True, saved=saved
        )
        delete.assert_called_once_with()
        create.assert_called_once()
        assert json.loads(state.read_text())["main_process"] == MAIN.to_record()
        logged = capsys.readouterr().out
        assert "Sandbox has no recorded main process; recreating" in logged
        assert "Sandbox identity changed" not in logged

    @pytest.mark.parametrize(
        "failing",
        [
            "stop_leftover_processes",
            "apply_phase_policy",
            "attach_provider",
            "wait_for_provider_env",
        ],
    )
    def test_a_sandbox_that_cannot_be_prepared_is_recreated(
        self, tmp_path, monkeypatch, capsys, failing
    ):
        # A survivor, a stale main process record or an unconfirmed attach
        # would otherwise fail every later run on the same sandbox.
        profile = SandboxProfile(egress=("npm",))
        saved = _profile_identity("Codex", None, "openai", profile)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=profile)

        def configure(steps):
            getattr(steps, failing).side_effect = RuntimeError("Could not stop: 1 survived")

        create, delete, state = self._setup(
            backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
        )
        delete.assert_called_once_with()
        create.assert_called_once()
        assert json.loads(state.read_text())["main_process"] == MAIN.to_record()
        logged = capsys.readouterr().out
        assert "could not prepare the existing sandbox: Could not stop: 1 survived" in logged
        assert "Sandbox could not be reused; recreating OpenShell sandbox" in logged

    def test_a_new_profile_sandbox_records_its_main_process_first(self, tmp_path, monkeypatch):
        profile = SandboxProfile(egress=("npm",))
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=profile)
        _, _, state = self._setup(backend, tmp_path, monkeypatch, exists=False, saved=None)
        names = [c[0] for c in self.steps.mock_calls]
        assert names == ["create", "find_main_process", "run_setup_steps"]
        saved = json.loads(state.read_text())
        assert saved["main_process"] == {"pid": MAIN.pid, "start_time": MAIN.start_time}
        # The record is kept out of identity matching.
        assert openshell_backend._identity_fields(saved) == openshell_backend._sandbox_identity(
            "Codex", None, "openai", profile=profile
        )

    def test_no_profile_records_no_main_process(self, tmp_path, monkeypatch):
        backend = create_backend("openshell", harness=mock.Mock())
        self._setup(backend, tmp_path, monkeypatch, exists=False, saved=None)
        self.steps.find_main_process.assert_not_called()

    def test_reuse_without_a_profile_does_not_touch_the_policy(self, tmp_path, monkeypatch):
        saved = openshell_backend._sandbox_identity("Codex", None, "openai")
        backend = create_backend("openshell", harness=mock.Mock())
        create, delete, _ = self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved)
        delete.assert_not_called()
        create.assert_not_called()
        # The record read at the top of the reuse decision; nothing else.
        assert self.steps.mock_calls == [mock.call.record()]

    def test_a_new_sandbox_needs_no_phase_switch(self, tmp_path, monkeypatch):
        backend = create_backend(
            "openshell", harness=mock.Mock(), sandbox_profile=SandboxProfile(egress=("npm",))
        )
        self._setup(backend, tmp_path, monkeypatch, exists=False, saved=None)
        self.apply_phase.assert_not_called()
        self.steps.stop_leftover_processes.assert_not_called()
        self.steps.detach_provider.assert_not_called()
        self.steps.attach_provider.assert_not_called()

    def test_adding_a_profile_recreates_a_sandbox_made_without_one(self, tmp_path, monkeypatch):
        saved = openshell_backend._sandbox_identity("Codex", None, "openai")
        backend = create_backend(
            "openshell", harness=mock.Mock(), sandbox_profile=SandboxProfile(egress=("npm",))
        )
        create, delete, _ = self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved)
        delete.assert_called_once_with()
        create.assert_called_once()

    _STALL = (
        "sandbox ci deletion did not finish within 60s; last poll: the sandbox was still present"
    )

    def _stalled_recreation(self, tmp_path, monkeypatch, delete_error):
        """A profile recreation whose sandbox.delete raises *delete_error*."""
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.delete.side_effect = delete_error

        return self._setup(
            backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
        )

    def test_a_stalled_sandbox_deletion_restarts_the_gateway_and_continues(
        self, tmp_path, monkeypatch, capsys
    ):
        # Reproduces the E2E flake: the recreation path's sandbox.delete
        # raises because OpenShell's background cleanup wedged. setup() must
        # recover instead of aborting.
        create, delete, state = self._stalled_recreation(
            tmp_path, monkeypatch, RuntimeError(self._STALL)
        )
        delete.assert_called_once_with()
        self.steps.record.assert_called_once_with()
        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        self.gateway_start.assert_called_once_with()
        create.assert_called_once()
        names = [c[0] for c in self.steps.mock_calls]
        assert names.index("record") < names.index("delete")
        assert names.index("delete") < names.index("reclaim")
        assert names.index("reclaim") < names.index("gateway_stop")
        assert names.index("gateway_stop") < names.index("gateway_start")
        assert names.index("gateway_start") < names.index("create")
        saved = json.loads(state.read_text())
        assert saved["profile_hash"] == profile_hash(SandboxProfile(egress=("npm", "goproxy")))
        assert saved["main_process"] == MAIN.to_record()
        logged = capsys.readouterr().out
        assert "Sandbox deletion did not finish" in logged
        assert "The stalled sandbox left no containers behind." in logged
        assert "Restarting OpenShell gateway after a stalled sandbox deletion" in logged

    def test_a_record_gone_before_the_delete_skips_the_reclaim_machinery(
        self, tmp_path, monkeypatch, capsys
    ):
        # R12-3: the bounded read reported not-found before the delete ran
        # (a background deletion finished after the exists() probe): the
        # deletion already finished, so there is nothing to delete or
        # reclaim. The recreation proceeds directly to provider handling
        # and a fresh create, and the gateway is not restarted.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            backend.harness.auth_mode_for_env.return_value = "anthropic"
            steps.record.return_value = None  # the record is gone

        self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure)
        self.steps.delete.assert_not_called()
        self.steps.reclaim.assert_not_called()
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()
        self.steps.create.assert_called_once()
        # The provider record still belongs to the running gateway, so the
        # auth-mode change still deletes it.
        self.provider.delete.assert_called_once()
        self.provider.setup.assert_called_once()
        assert self.provider.setup.call_args.kwargs["auth_mode"] == "anthropic"
        logged = capsys.readouterr().out
        assert "Restarting OpenShell gateway after a stalled sandbox deletion" not in logged

    def test_a_replacement_recreated_during_the_wait_is_never_reclaimed(
        self, tmp_path, monkeypatch, capsys
    ):
        # A concurrent process can recreate a sandbox named 'ci' at any time
        # during the delete wait. The reclaim receives the id captured
        # before the delete and nothing else: the record is never re-read by
        # name, so the replacement's containers cannot be killed.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)

        self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure)
        # The record is read exactly once: at the top of the recreation branch.
        self.steps.record.assert_called_once_with()
        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        assert self.steps.reclaim.call_args.args == (self._CAPTURED_ID,)

    def test_a_stalled_delete_whose_sidecar_clear_fails_keeps_the_gateway(
        self, tmp_path, monkeypatch, capsys
    ):
        # R66-1: the reclaim confirms the containers gone, but the on-disk
        # sidecar unlink fails: setup() must not stop or restart the gateway
        # over the kept one (the stale sidecar a retry loads would dead-end
        # its settlement through the dropped socket record), so the run
        # aborts with the gateway kept and no new sandbox is created.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)
        sidecar = tmp_path / "state.json.pending-reclaim.json"
        real_unlink = Path.unlink

        def failing_unlink(self, *args, **kwargs):
            if self.name == sidecar.name:
                raise OSError(13, "Permission denied")
            return real_unlink(self, *args, **kwargs)

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)

        monkeypatch.setattr(Path, "unlink", failing_unlink)
        with pytest.raises(RuntimeError, match="pending-reclaim state could not be cleared on"):
            self._setup(
                backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
            )

        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        # The reclaim reported, but the clear failed: no teardown, no restart.
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()
        self.steps.create.assert_not_called()
        self.provider.setup.assert_not_called()
        assert sidecar.exists()
        assert backend._pending_clear_failed is True
        assert backend._gateway_preserved_for_reclaim is True
        logged = capsys.readouterr().out
        assert "could not be cleared on disk" in logged

    def test_a_stall_with_a_failed_capture_fails_closed(self, tmp_path, monkeypatch, capsys):
        # The capture failed before the delete, so the cleanup cannot be
        # confirmed and no container can be attributed to the stalled
        # sandbox: fail setup with no gateway restart and no new sandbox.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.record.side_effect = RuntimeError(
                "could not read the OpenShell sandbox record for sandbox ci"
            )
            steps.delete.side_effect = RuntimeError(self._STALL)

        with pytest.raises(RuntimeError, match="could not be captured"):
            self._setup(
                backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
            )
        # The pre-delete flow proceeded despite the capture failure...
        self.steps.delete.assert_called_once_with()
        # ...but the stalled cleanup aborts without touching anything.
        self.steps.reclaim.assert_not_called()
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()
        self.steps.create.assert_not_called()
        self.provider.setup.assert_not_called()
        logged = capsys.readouterr().out
        assert "WARNING: could not read the existing sandbox record" in logged

    def test_a_stall_with_a_permission_error_capture_fails_closed(
        self, tmp_path, monkeypatch, capsys
    ):
        # A spawn-level OSError (PermissionError, EAGAIN, ENOMEM) from the id
        # capture is a capture failure like any other: the delete proceeds,
        # and on the stall setup fails closed exactly like the tolerated
        # RuntimeError capture.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.record.side_effect = PermissionError("spawn denied")
            steps.delete.side_effect = RuntimeError(self._STALL)

        with pytest.raises(RuntimeError, match="could not be captured"):
            self._setup(
                backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
            )
        # The pre-delete flow proceeded despite the capture failure...
        self.steps.delete.assert_called_once_with()
        # ...but the stalled cleanup aborts without touching anything.
        self.steps.reclaim.assert_not_called()
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()
        self.steps.create.assert_not_called()
        self.provider.setup.assert_not_called()
        logged = capsys.readouterr().out
        assert "WARNING: could not read the existing sandbox record" in logged

    def test_a_stall_with_a_missing_id_preserves_the_gateway_through_the_backstop(
        self, tmp_path, monkeypatch, capsys
    ):
        # A stall whose record carries no id fails closed: the flag must be
        # recorded before the raise, so the automatic best-effort stop() at
        # the end of the run retries the delete and reclaim instead of
        # tearing the wedged record away. The backstop's own tolerant record
        # read can succeed where the first failed.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)
        wedged_no_id = {"name": "ci", "workspace": "default", "phase": "Deleting"}

        def configure(steps):
            steps.record.return_value = dict(wedged_no_id)  # no id to attribute
            steps.delete.side_effect = RuntimeError(self._STALL)

        with pytest.raises(RuntimeError, match="could not be captured"):
            self._setup(
                backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
            )
        assert backend._gateway_preserved_for_reclaim is True
        self.gateway_stop.assert_not_called()
        capsys.readouterr()

        # The backstop: the record read succeeds this time and the reclaim
        # fails like the first one, so the gateway must stay up.
        wedged = {
            "id": self._CAPTURED_ID,
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }
        openshell = "agentic_ci.backends.openshell"
        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch(f"{openshell}.sandbox.delete", side_effect=RuntimeError(self._STALL)),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError(
                    "could not reclaim the stalled sandbox's containers: still present"
                ),
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        reclaim.assert_called_once_with(self._CAPTURED_ID)
        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True

    def test_a_stall_with_a_failing_reclaim_preserves_the_gateway_through_the_backstop(
        self, tmp_path, monkeypatch, capsys
    ):
        # Same fail-closed raise, this time from the reclaim: the flag must
        # be recorded when the reclaim raises, not only on the success path.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.reclaim.side_effect = RuntimeError(
                "could not reclaim the stalled sandbox's containers: still present"
            )

        with pytest.raises(RuntimeError, match="could not reclaim"):
            self._setup(
                backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
            )
        assert backend._gateway_preserved_for_reclaim is True
        self.gateway_stop.assert_not_called()
        capsys.readouterr()

        wedged = {
            "id": self._CAPTURED_ID,
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }
        openshell = "agentic_ci.backends.openshell"
        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch(f"{openshell}.sandbox.delete", side_effect=RuntimeError(self._STALL)),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError(
                    "could not reclaim the stalled sandbox's containers: still present"
                ),
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        reclaim.assert_called_once_with(self._CAPTURED_ID)
        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True

    def test_an_interrupted_reclaim_preserves_the_gateway_through_the_backstop(
        self, tmp_path, monkeypatch, capsys
    ):
        # The skill session's backstop catches BaseException from setup() and
        # then calls stop(), so a KeyboardInterrupt during the reclaim is a
        # supported path: the flag is set BEFORE the call, so the flag
        # survives the interrupt and the backstop retries instead of tearing
        # the record away.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.reclaim.side_effect = KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            self._setup(
                backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
            )
        assert backend._gateway_preserved_for_reclaim is True
        self.gateway_stop.assert_not_called()
        capsys.readouterr()

        wedged = {
            "id": self._CAPTURED_ID,
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }
        openshell = "agentic_ci.backends.openshell"
        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch(f"{openshell}.sandbox.delete", side_effect=RuntimeError(self._STALL)),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError(
                    "could not reclaim the stalled sandbox's containers: still present"
                ),
            ),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True

    def test_a_reclaimed_success_leaves_the_flag_cleared_and_the_backstop_tears_down(
        self, tmp_path, monkeypatch, capsys
    ):
        # The reclaimed-success flow is unchanged: no preserve is recorded,
        # and the end-of-run backstop tears the gateway down normally.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.reclaim.return_value = ["openshell-ci-wedged"]

        self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure)
        assert backend._gateway_preserved_for_reclaim is False
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        self.gateway_start.assert_called_once_with()
        capsys.readouterr()

        wedged = {
            "id": self._CAPTURED_ID,
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }
        openshell = "agentic_ci.backends.openshell"
        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        delete_mock.assert_called_once_with()
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        assert backend._gateway_preserved_for_reclaim is False

    def test_a_surviving_old_gateway_aborts_the_recovery_before_start(
        self, tmp_path, monkeypatch, capsys
    ):
        # R40-1: the stalled-delete recovery restarts the gateway only
        # after a confirmed stop. When the kill missed (the stop()
        # returns False), starting a replacement could not bind while
        # the wedged process holds the port, and the CLI registration
        # may attach to it with its Deleting record: the pending state
        # is kept and the recovery aborts instead.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.reclaim.return_value = ["openshell-ci-wedged"]

        with pytest.raises(RuntimeError, match="survived the teardown"):
            self._setup(
                backend,
                tmp_path,
                monkeypatch,
                exists=True,
                saved=saved,
                configure=configure,
                gateway_stop_return=False,
            )
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        self.gateway_start.assert_not_called()
        self.steps.create.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        assert backend._pending_reclaim_id == self._CAPTURED_ID
        sidecar = tmp_path / "state.json.pending-reclaim.json"
        # The containers were reclaimed before the teardown ran; only the
        # gateway lingers, so the cleanup is recorded as confirmed (R43-1).
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": self._CAPTURED_ID,
            "containers_confirmed": True,
        }
        logged = capsys.readouterr().out
        assert "The old gateway survived the teardown" in logged

    def test_a_surviving_old_gateway_aborts_the_preserved_confirmation_before_start(
        self, tmp_path, monkeypatch, capsys
    ):
        # R40-1/R19-1: the strict confirmation succeeds (the reclaim
        # reports), but the old gateway then survives its stop(), so the
        # confirmation itself raises before setup() proceeds to a gateway
        # start: no new gateway binds over the wedged one. The pending
        # state is kept for a retry.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)
        backend._gateway_preserved_for_reclaim = True

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.reclaim.return_value = ["openshell-ci-wedged"]

        with pytest.raises(RuntimeError, match="survived the teardown"):
            self._setup(
                backend,
                tmp_path,
                monkeypatch,
                exists=True,
                saved=saved,
                configure=configure,
                gateway_stop_return=False,
            )
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        self.gateway_start.assert_not_called()
        self.steps.create.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        sidecar = tmp_path / "state.json.pending-reclaim.json"
        assert sidecar.exists()
        logged = capsys.readouterr().out
        assert "The old gateway survived the teardown" in logged

    def test_a_preserved_flag_is_confirmed_before_the_run_continues(
        self, tmp_path, monkeypatch, capsys
    ):
        # R19-1: on a retry, setup() confirms the pending preserve first:
        # the strict confirmation finds the delete stalled, the reclaim
        # succeeds, the flag is cleared, and setup proceeds to a new
        # sandbox. gateway.start is called only in the normal flow, never
        # by the confirmation itself.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)
        backend._gateway_preserved_for_reclaim = True

        def configure(steps):
            # The confirmation's stop() takes the stall; the recreation's
            # delete after the confirmation succeeds.
            steps.delete.side_effect = [RuntimeError(self._STALL), None]
            steps.reclaim.return_value = ["openshell-ci-wedged"]

        self._setup(
            backend,
            tmp_path,
            monkeypatch,
            exists=True,
            saved=saved,
            configure=configure,
            is_running=[True, False, False],
        )
        assert backend._gateway_preserved_for_reclaim is False
        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        self.gateway_start.assert_called_once_with()
        self.steps.create.assert_called_once()
        out = capsys.readouterr().out
        assert "confirming before this run" in out

    def test_a_preserved_flag_with_a_failing_reclaim_aborts_and_keeps_the_gateway(
        self, tmp_path, monkeypatch, capsys
    ):
        # R19-1: on a retry, a failed confirmation aborts setup before any
        # gateway or sandbox is touched: the strict stop keeps the
        # gateway (no gateway.stop), the preserve stays recorded, and no
        # sandbox is created over the untracked leftovers.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)
        backend._gateway_preserved_for_reclaim = True

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.reclaim.side_effect = RuntimeError(
                "could not reclaim the stalled sandbox's containers: still present"
            )

        with pytest.raises(RuntimeError, match="could not reclaim"):
            self._setup(
                backend,
                tmp_path,
                monkeypatch,
                exists=True,
                saved=saved,
                configure=configure,
                is_running=False,
            )
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()
        self.steps.create.assert_not_called()
        self.provider.setup.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        out = capsys.readouterr().out
        assert "confirming before this run" in out

    def test_a_preserved_flag_with_a_dead_gateway_is_settled_before_the_run(
        self, tmp_path, monkeypatch, capsys
    ):
        # R42-1/R19-1: when the preserve was recorded after the previous
        # stop() unregistered the CLI entry, the gateway process is actually
        # gone and is_running() answers False. The confirmation inherits the
        # port pre-check through stop(): it settles the pending obligation
        # directly against the podman store (the record read and the delete
        # are never attempted), clears the flag, and setup proceeds to a
        # fresh gateway and sandbox.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)
        backend._gateway_preserved_for_reclaim = True
        backend._pending_reclaim_id = self._CAPTURED_ID

        def configure(steps):
            steps.reclaim.return_value = ["openshell-ci-wedged"]

        # After the settle + a fresh gateway, the store holds no sandbox
        # for this run: exists() is False, so setup takes the create path.
        self._setup(
            backend,
            tmp_path,
            monkeypatch,
            exists=False,
            saved=saved,
            configure=configure,
            is_running=False,
            port_listening=False,
        )
        assert backend._gateway_preserved_for_reclaim is False
        assert backend._pending_reclaim_id is None
        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        self.gateway_start.assert_called_once_with()
        self.steps.create.assert_called_once()
        out = capsys.readouterr().out
        assert "confirming before this run" in out

    def test_a_preserved_flag_with_a_dead_gateway_and_a_failing_reclaim_aborts(
        self, tmp_path, monkeypatch, capsys
    ):
        # R42-1/R19-1: the same abort contract as a failing confirmation
        # with a live gateway, but the gateway process is actually gone:
        # the confirmation settles through the podman store, and a failing
        # reclaim still aborts setup before any gateway or sandbox is
        # touched (no gateway.stop, the preserve stays recorded, no sandbox
        # is created over the untracked leftovers).
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)
        backend._gateway_preserved_for_reclaim = True
        backend._pending_reclaim_id = self._CAPTURED_ID

        def configure(steps):
            steps.reclaim.side_effect = RuntimeError(
                "could not reclaim the stalled sandbox's containers: still present"
            )

        with pytest.raises(RuntimeError, match="could not be confirmed reclaimed"):
            self._setup(
                backend,
                tmp_path,
                monkeypatch,
                exists=True,
                saved=saved,
                configure=configure,
                is_running=False,
                port_listening=False,
            )
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()
        self.steps.create.assert_not_called()
        self.provider.setup.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        out = capsys.readouterr().out
        assert "confirming before this run" in out

    def test_a_plain_setup_without_the_flag_never_runs_the_confirmation(
        self, tmp_path, monkeypatch, capsys
    ):
        # R19-1: with no preserve recorded the confirmation block is a
        # no-op: setup proceeds as it did before, straight into the
        # normal flow.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        create, _, _ = self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved)

        create.assert_called_once()
        out = capsys.readouterr().out
        assert "confirming before this run" not in out

    def test_a_confirmed_absent_record_never_reaches_the_delete(
        self, tmp_path, monkeypatch, capsys
    ):
        # R12-3: the capture saw the not-found signature (the bounded read
        # succeeded and reported not-found), so the deletion already
        # finished and there is nothing to attribute. The recreation
        # proceeds directly to create; the delete is never reached, even if
        # it would stall, and the reclaim never runs.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.record.return_value = None  # the record is gone
            steps.delete.side_effect = RuntimeError(self._STALL)

        self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure)
        self.steps.delete.assert_not_called()
        self.steps.reclaim.assert_not_called()
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()
        self.steps.create.assert_called_once()
        self.provider.setup.assert_called_once()
        logged = capsys.readouterr().out
        assert "The sandbox is gone; creating a fresh one" in logged

    def test_the_recovery_path_prints_the_shared_stall_note_not_the_old_may_remain_line(
        self, tmp_path, monkeypatch, capsys
    ):
        # The note is shared with stop()'s handler via _STALLED_DELETE_NOTE, and
        # the recovery path reclaims the containers itself, so it must not also
        # tell the operator they may remain.
        self._stalled_recreation(tmp_path, monkeypatch, RuntimeError(self._STALL))
        logged = capsys.readouterr().out
        assert openshell_backend._STALLED_DELETE_NOTE in logged
        assert "compute-driver subprocess" in logged
        assert "may remain" not in logged

    def test_a_reclaim_that_removes_live_containers_continues(self, tmp_path, monkeypatch, capsys):
        # The recreation path reclaims the stalled sandbox's containers before
        # the gateway restart; setup() then continues and logs what was removed.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.reclaim.return_value = ["openshell-default--ci-abc"]

        self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure)
        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        self.gateway_start.assert_called_once_with()
        self.steps.create.assert_called_once()
        logged = capsys.readouterr().out
        assert "Stopped and removed the stalled sandbox's containers by label:" in logged
        assert "openshell-default--ci-abc" in logged

    def test_a_reclaim_failure_aborts_setup_without_a_restart_or_a_create(
        self, tmp_path, monkeypatch
    ):
        # Fail closed: when the reclamation cannot be confirmed, setup() must
        # raise instead of creating another sandbox over untracked leftovers.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.reclaim.side_effect = RuntimeError(
                "could not read the OpenShell sandbox record for sandbox ci"
            )

        with pytest.raises(RuntimeError, match="could not read the OpenShell sandbox record"):
            self._setup(
                backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
            )
        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()
        self.steps.create.assert_not_called()
        self.provider.setup.assert_not_called()

    def test_the_provider_delete_is_skipped_after_a_gateway_restart(self, tmp_path, monkeypatch):
        # The fresh gateway has no provider record; running `provider delete`
        # against it with check=True would fail.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            backend.harness.auth_mode_for_env.return_value = "anthropic"
            steps.delete.side_effect = RuntimeError(self._STALL)

        self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure)
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        self.gateway_start.assert_called_once_with()
        self.provider.delete.assert_not_called()
        self.provider.setup.assert_called_once()
        assert self.provider.setup.call_args.kwargs["auth_mode"] == "anthropic"
        self.steps.create.assert_called_once()

    def test_a_non_stall_delete_failure_does_not_restart_the_gateway(self, tmp_path, monkeypatch):
        # A CalledProcessError from the delete command is a different failure
        # family (gateway not running, sandbox-not-found race, workspace
        # authz) where a gateway restart is not the remedy.
        with pytest.raises(subprocess.CalledProcessError):
            self._stalled_recreation(
                tmp_path,
                monkeypatch,
                subprocess.CalledProcessError(1, ["openshell", "sandbox", "delete", "ci"]),
            )
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()
        self.steps.create.assert_not_called()

    def test_the_gateway_recovery_is_one_shot(self, tmp_path, monkeypatch):
        # If the recreated sandbox cannot be created after the restart, the
        # error propagates: no retry, no second delete attempt.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.create.side_effect = RuntimeError("sandbox create exploded")

        with pytest.raises(RuntimeError, match="sandbox create exploded"):
            self._setup(
                backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
            )
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        self.gateway_start.assert_called_once_with()
        self.steps.delete.assert_called_once_with()
        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        self.steps.create.assert_called_once()

    @pytest.mark.parametrize("failing", ["gateway_stop", "gateway_start"])
    def test_a_failed_gateway_restart_propagates_without_a_retry(
        self, tmp_path, monkeypatch, failing
    ):
        # If the recovery's own gateway stop/start raises, the error
        # propagates out of setup(): no retry, no sandbox.create, and no
        # second delete attempt.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)
            getattr(steps, failing).side_effect = RuntimeError("gateway restart exploded")

        with pytest.raises(RuntimeError, match="gateway restart exploded"):
            self._setup(
                backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
            )
        self.steps.delete.assert_called_once_with()
        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        self.steps.create.assert_not_called()
        self.provider.setup.assert_not_called()
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        if failing == "gateway_stop":
            self.gateway_start.assert_not_called()
        else:
            self.gateway_start.assert_called_once_with()

    def test_a_mid_deletion_record_is_never_reused(self, tmp_path, monkeypatch, capsys):
        # A record already in phase Deleting (wedged by an earlier run) must
        # not be reused: the reuse probe is a no-op without a profile, so the
        # run would fail later with 'sandbox ci is not ready' instead of
        # reaching the recovery. The recreation path takes it instead, with
        # its own reason line.
        profile = SandboxProfile(egress=("npm",))
        saved = _profile_identity("Codex", None, "openai", profile)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=profile)

        def configure(steps):
            steps.record.return_value = {
                "id": self._CAPTURED_ID,
                "name": "ci",
                "workspace": "default",
                "phase": "Deleting",
            }

        create, delete, _ = self._setup(
            backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
        )
        delete.assert_called_once_with()
        create.assert_called_once()
        logged = capsys.readouterr().out
        assert "Sandbox already exists" not in logged
        assert "Sandbox is mid-deletion; recreating OpenShell sandbox" in logged
        # The id passed to the reclaim comes from the record read.
        self.steps.record.assert_called_once_with()

    def test_a_ready_record_is_reused(self, tmp_path, monkeypatch, capsys):
        # A matching identity plus a Ready-phase record still reuses the
        # sandbox: no delete, no create.
        profile = SandboxProfile(egress=("npm",))
        saved = _profile_identity("Codex", None, "openai", profile)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=profile)

        def configure(steps):
            steps.record.return_value = dict(self._READY_RECORD)

        create, delete, _ = self._setup(
            backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
        )
        delete.assert_not_called()
        create.assert_not_called()
        logged = capsys.readouterr().out
        assert "Sandbox already exists" in logged
        assert "mid-deletion" not in logged
        assert "recreating OpenShell sandbox" not in logged

    def test_a_record_read_failure_is_tolerated_and_reuses_as_before(
        self, tmp_path, monkeypatch, capsys
    ):
        # A record read failure is tolerated: setup proceeds exactly as
        # before (reuse or recreate per identity), and a stall fail-closes.
        profile = SandboxProfile(egress=("npm",))
        saved = _profile_identity("Codex", None, "openai", profile)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=profile)

        def configure(steps):
            steps.record.side_effect = RuntimeError("gateway down")

        create, delete, _ = self._setup(
            backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
        )
        delete.assert_not_called()
        create.assert_not_called()
        logged = capsys.readouterr().out
        assert "WARNING: could not read the existing sandbox record: gateway down" in logged

    def test_a_confirmed_absent_record_is_recreated_without_reuse_or_delete(
        self, tmp_path, monkeypatch, capsys
    ):
        # R12-3: a background deletion finished between the exists() probe
        # and the record read. The bounded read succeeded and reported
        # not-found, so the sandbox is gone: reuse must not return success
        # with nothing behind it, and the delete and reclaim must not run
        # (there is nothing to delete). The flow proceeds directly to a
        # fresh create.
        profile = SandboxProfile(egress=("npm",))
        saved = _profile_identity("Codex", None, "openai", profile)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=profile)

        def configure(steps):
            steps.record.return_value = None

        create, delete, _ = self._setup(
            backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure
        )
        delete.assert_not_called()
        self.steps.reclaim.assert_not_called()
        create.assert_called_once()
        logged = capsys.readouterr().out
        assert "Sandbox already exists" not in logged
        assert "The sandbox is gone; creating a fresh one" in logged

    def test_the_reclaimed_id_comes_from_the_record_read(self, tmp_path, monkeypatch):
        # The pre-delete capture is the record read at the top of the
        # recreation branch; the reclaim receives its id.
        old = SandboxProfile(egress=("npm",))
        new = SandboxProfile(egress=("npm", "goproxy"))
        saved = _profile_identity("Codex", None, "openai", old)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=new)
        record_id = "id-from-record-02"

        def configure(steps):
            steps.record.return_value = {
                "id": record_id,
                "name": "ci",
                "workspace": "default",
                "phase": "Deleting",
            }
            steps.delete.side_effect = RuntimeError(self._STALL)

        self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved, configure=configure)
        # One record read, before the delete; the reclaim gets its id.
        self.steps.record.assert_called_once_with()
        self.steps.reclaim.assert_called_once_with(record_id)

    def test_config_change_path_aborts_when_the_strict_reclaim_fails(
        self, tmp_path, monkeypatch, capsys
    ):
        # setup()'s config-change branch continues to a new gateway and a
        # new sandbox, so an unconfirmed reclaim must abort it there, like
        # the direct recreation path fail-closes on the same condition.
        # R11-1: the strict abort leaves the gateway running; stopping it
        # would destroy the only record of the id.
        saved = openshell_backend._sandbox_identity("Codex", None, "openai")
        backend = create_backend("openshell", harness=mock.Mock())

        def configure(steps):
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.reclaim.side_effect = RuntimeError(
                "could not reclaim the stalled sandbox's containers: still present"
            )

        with pytest.raises(RuntimeError, match="could not reclaim"):
            self._setup(
                backend,
                tmp_path,
                monkeypatch,
                exists=True,
                saved=saved,
                configure=configure,
                is_running=[True, True],
                config_current=False,
            )
        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()
        self.steps.create.assert_not_called()
        self.provider.setup.assert_not_called()
        out = capsys.readouterr().out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out
        assert "Gateway stopped" not in out

    def test_config_change_path_aborts_when_the_capture_fails(self, tmp_path, monkeypatch, capsys):
        # A record read failure cannot confirm the cleanup either, but the
        # bounded delete is attempted now: a successful delete would confirm
        # absence (its poll loop saw the not-found signature). A stall keeps
        # the config-change path from proceeding to a fresh gateway and a new
        # sandbox: under strict_reclaim the unconfirmable-capture outcome
        # raises ('could not be confirmed'), the gateway stays running.
        saved = openshell_backend._sandbox_identity("Codex", None, "openai")
        backend = create_backend("openshell", harness=mock.Mock())

        def configure(steps):
            steps.record.side_effect = RuntimeError("gateway down")
            steps.delete.side_effect = RuntimeError(self._STALL)

        with pytest.raises(RuntimeError, match="could not be confirmed"):
            self._setup(
                backend,
                tmp_path,
                monkeypatch,
                exists=True,
                saved=saved,
                configure=configure,
                is_running=[True, True, True],
                config_current=False,
            )
        self.steps.delete.assert_called_once_with()
        self.steps.reclaim.assert_not_called()
        self.gateway_stop.assert_not_called()
        self.gateway_start.assert_not_called()
        self.steps.create.assert_not_called()
        self.provider.setup.assert_not_called()
        out = capsys.readouterr().out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out
        assert "Gateway stopped" not in out

    def test_config_change_path_proceeds_when_the_reclaim_succeeds(self, tmp_path, monkeypatch):
        # The same stalled delete with a successful reclaim: the
        # config-change path continues to a fresh gateway and a new sandbox.
        saved = openshell_backend._sandbox_identity("Codex", "old-img", "openai")
        backend = create_backend("openshell", harness=mock.Mock(), image="new-img")

        def configure(steps):
            # The config-change stop() takes the stall; the recreation's
            # delete after the restart succeeds.
            steps.delete.side_effect = [RuntimeError(self._STALL), None]
            steps.reclaim.return_value = ["openshell-ci-old"]

        self._setup(
            backend,
            tmp_path,
            monkeypatch,
            exists=True,
            saved=saved,
            configure=configure,
            is_running=[True, True, False],
            config_current=False,
        )
        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        self.gateway_start.assert_called_once_with()
        self.steps.create.assert_called_once()

    def test_config_change_path_proceeds_when_the_capture_fails_and_the_delete_succeeds(
        self, tmp_path, monkeypatch, capsys
    ):
        # R13-2: a record read that fails transiently must not abort the
        # config-change path when the bounded delete then succeeds: a
        # successful delete is a confirmation of absence (its poll loop saw
        # the not-found signature), so the strict stop confirms the cleanup
        # and setup proceeds to a fresh gateway and a new sandbox.
        saved = openshell_backend._sandbox_identity("Codex", None, "openai")
        backend = create_backend("openshell", harness=mock.Mock())

        def configure(steps):
            # One read (inside the strict stop) fails; the bounded delete
            # then succeeds (the sandbox is really gone).
            steps.record.side_effect = RuntimeError("gateway down")

        self._setup(
            backend,
            tmp_path,
            monkeypatch,
            exists=False,
            saved=saved,
            configure=configure,
            is_running=[True, True, True, False],
            config_current=False,
        )
        self.steps.delete.assert_called_once_with()
        self.steps.reclaim.assert_not_called()
        self.gateway_stop.assert_called_once_with(keep_podman_service=False)
        self.gateway_start.assert_called_once_with()
        self.steps.create.assert_called_once()
        out = capsys.readouterr().out
        # The strict stop confirmed absence (the delete's poll loop saw the
        # not-found signature), logged the deletion, and did not preserve
        # the gateway.
        assert "Sandbox deleted" in out
        assert "Gateway left running with the wedged record" not in out

    def test_a_strict_abort_leaves_the_record_so_the_next_setup_recreates(
        self, tmp_path, monkeypatch, capsys
    ):
        # R11-1, end to end of one abort plus one retry: the config-change
        # setup raises on the unconfirmed reclaim and must leave the gateway
        # running (stopping it would destroy the only record of the id). A
        # following setup() with the wedged record then takes the
        # mid-deletion recreation path instead of creating a sandbox
        # directly over the leftovers. The profile is unchanged: only the
        # gateway config changed, so the saved identity still matches.
        profile = SandboxProfile(egress=("npm",))
        saved = _profile_identity("Codex", None, "openai", profile)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=profile)
        wedged = {
            "id": self._CAPTURED_ID,
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }

        def configure(steps):
            steps.record.return_value = dict(wedged)
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.reclaim.side_effect = RuntimeError(
                "could not reclaim the stalled sandbox's containers: still present"
            )

        with pytest.raises(RuntimeError, match="could not reclaim"):
            self._setup(
                backend,
                tmp_path,
                monkeypatch,
                exists=True,
                saved=saved,
                configure=configure,
                is_running=[True, True],
                config_current=False,
            )
        self.steps.reclaim.assert_called_once_with(self._CAPTURED_ID)
        self.gateway_stop.assert_not_called()
        out = capsys.readouterr().out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out

        # The gateway is still running and still holds the wedged record:
        # the next setup() first confirms the pending preserve (R19-1). Its
        # own teardown replaces the gateway with a fresh one (a fresh
        # gateway holds no record for the old sandbox and no provider
        # either), so the retry models exactly that: the strict gate reads
        # the wedged record once more, and the fresh gateway reports no
        # sandbox and no provider, skipping the sandbox_exists block and
        # going straight to provider setup and creation.
        def configure_retry(steps):
            steps.record.return_value = dict(wedged)
            steps.delete.side_effect = RuntimeError(self._STALL)
            steps.reclaim.return_value = ["openshell-ci-wedged"]

        create, delete, _ = self._setup(
            backend,
            tmp_path,
            monkeypatch,
            exists=False,
            saved=saved,
            configure=configure_retry,
            # The confirmation gate probes once (gateway still up), then
            # the gateway section's config and start checks both read the
            # fresh gateway as down.
            is_running=[True, False, False],
            config_current=True,
        )
        logged = capsys.readouterr().out
        assert "confirming before this run" in logged
        assert "Sandbox deletion did not finish" in logged
        assert "The sandbox is gone; creating a fresh one" not in logged
        # One confirmation cycle: one record read, one stalled delete, one
        # reclaim, one teardown - then the fresh gateway serves no sandbox,
        # so setup creates directly.
        assert self.steps.record.call_count == 1
        assert delete.call_count == 1
        assert self.steps.reclaim.call_count == 1
        assert self.gateway_stop.call_count == 1
        assert self.gateway_start.call_count == 1
        create.assert_called_once()


class TestStop:
    """stop() must not let a stalled cleanup flip a finished run's exit code."""

    _ID = "captured-stop-id-01"
    _RECORD = json.dumps(
        {"id": _ID, "name": "ci", "workspace": "default", "phase": "Deleting"}
    ).encode()

    @staticmethod
    def _hung_run(args, **kwargs):
        # The delete RPC is bounded, so a wedged gateway hangs the accept.
        if args[:3] == ["openshell", "sandbox", "delete"]:
            assert kwargs.get("timeout") == sandbox._DELETE_ACCEPT_TIMEOUT_SECONDS
            raise subprocess.TimeoutExpired(args, sandbox._DELETE_ACCEPT_TIMEOUT_SECONDS)
        if args[-2:] == ["-o", "json"]:
            return _completed(0, stdout=TestStop._RECORD)
        return _completed(0)  # sandbox get: cleanup still pending

    def _make_backend(self, tmp_path, monkeypatch):
        state = tmp_path / "state.json"
        saved = '{"auth_mode": "openai", "harness": "Codex", "image": null}\n'
        state.write_text(saved)
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(state))
        monkeypatch.setenv("HOME", str(tmp_path))
        backend = create_backend("openshell", harness=mock.Mock())
        return backend, state, saved

    def test_an_unconfirmed_probe_preserves_the_identity_and_gateway(
        self, tmp_path, monkeypatch, capsys
    ):
        # A probe that cannot run (spawn failure, undecodable output) says
        # nothing about the gateway, so a plain standalone stop acts on
        # nothing: no erasure, no teardown, only a warning; the next run
        # can confirm and clean up safely.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", side_effect=OSError(11)),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists"),
            mock.patch(f"{openshell}.sandbox.record"),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        gateway_stop.assert_not_called()
        assert state.read_text() == saved
        out = capsys.readouterr().out
        assert "keeping the sandbox identity and the gateway" in out
        assert "No sandbox to stop" not in out

    def test_a_strict_unconfirmed_probe_decides_with_the_record_read(
        self, tmp_path, monkeypatch, capsys
    ):
        # Under strict_reclaim the same unconfirmed probe routes into the
        # bounded, signature-checked record read, exactly like a False
        # probe: the record decides, not the probe.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"
        wedged_record = {"id": "abc", "name": "ci", "workspace": "default", "phase": "Deleting"}

        with (
            mock.patch(f"{openshell}.gateway.is_running", side_effect=OSError(11)),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged_record)),
            mock.patch(
                f"{openshell}.sandbox.delete", side_effect=RuntimeError("deletion did not finish")
            ),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers", return_value=[]
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop(strict_reclaim=True)

        exists_mock.assert_not_called()
        reclaim.assert_called_once_with("abc")
        gateway_stop.assert_called_once()
        assert backend._gateway_preserved_for_reclaim is False
        # The delete stalled, so the identity is not cleared here; the next
        # run's fresh gateway reports no sandbox and clears it before the
        # create.
        assert state.read_text() == saved
        out = capsys.readouterr().out
        assert "WARNING: the gateway status probe failed" in out
        assert "No sandbox to stop" not in out

    def test_a_hung_delete_command_is_logged_and_the_gateway_still_stops(
        self, tmp_path, monkeypatch, capsys
    ):
        # The delete RPC is bounded, so a wedged gateway hangs the accept;
        # it falls through to the wait loop, whose RuntimeError reaches
        # stop(): it is logged, not raised, the identity file is kept, and
        # the gateway is stopped either way.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run) as run,
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(f"{openshell}.gateway._kill_podman_service") as kill_service,
        ):
            backend.stop()

        # the id capture, the hung delete, three get polls; the reclaim then
        # fails closed (the gateway recorded no socket and HOME is empty):
        # logged, not raised
        assert run.call_count == 5
        gateway_stop.assert_called_once_with(keep_podman_service=True)
        kill_service.assert_called_once_with()
        out = capsys.readouterr().out
        assert "Sandbox deletion did not finish" in out
        assert "deletion did not finish within 60s; last poll: the sandbox was still present" in out
        assert "(the initial delete command also did not return within 60s)" in out
        assert "Sandbox deleted" not in out
        assert "Gateway stopped" in out
        # The identity is kept: the sandbox was not deleted.
        assert state.read_text() == saved

    def test_the_stall_note_and_the_leftover_containers_line_are_both_printed(
        self, tmp_path, monkeypatch, capsys
    ):
        # The note is shared with setup()'s recovery path via _STALLED_DELETE_NOTE;
        # stop() attempts the reclaim best effort, and here it fails (the gateway
        # recorded no socket and HOME is empty), so stop() also says the
        # containers may remain.
        backend, _, _ = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop"),
        ):
            backend.stop()

        out = capsys.readouterr().out
        assert openshell_backend._STALLED_DELETE_NOTE in out
        assert "compute-driver subprocess" in out
        assert "Reclaim attempt in stop() failed" in out
        assert "Leftover sandbox containers may remain untracked" in out

    def test_a_stalled_delete_plus_a_successful_reclaim_logs_the_removed_names(
        self, tmp_path, monkeypatch, capsys
    ):
        # The gateway still serves the record, so stop() attempts the same
        # reclaim the setup() recovery path runs: the removed names are
        # logged and the exit path is unchanged. The reclaim receives the id
        # captured before the delete.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                return_value=["openshell-ci-abc"],
            ) as reclaim,
        ):
            backend.stop()

        reclaim.assert_called_once_with(self._ID)
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        out = capsys.readouterr().out
        assert "Stopped and removed the stalled sandbox's containers" in out
        assert "openshell-ci-abc" in out
        assert "Leftover sandbox containers may remain untracked" not in out
        assert "Sandbox deleted" not in out
        assert "Gateway stopped" in out
        # The identity is kept: the sandbox was not deleted.
        assert state.read_text() == saved

    def test_a_stalled_delete_plus_a_failing_reclaim_logs_and_completes(
        self, tmp_path, monkeypatch, capsys
    ):
        # A reclaim failure must not flip a finished run's exit code: the
        # RuntimeError is logged, stop() completes and the gateway stops.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(f"{openshell}.gateway._kill_podman_service") as kill_service,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError(
                    "could not read the OpenShell sandbox record for sandbox ci"
                ),
            ) as reclaim,
        ):
            backend.stop()

        reclaim.assert_called_once_with(self._ID)
        gateway_stop.assert_called_once_with(keep_podman_service=True)
        kill_service.assert_called_once_with()
        out = capsys.readouterr().out
        assert "Reclaim attempt in stop() failed" in out
        assert "could not read the OpenShell sandbox record" in out
        assert "Leftover sandbox containers may remain untracked" in out
        assert "Gateway stopped" in out
        assert state.read_text() == saved

    def test_a_permission_error_from_the_reclaim_does_not_escape_stop(
        self, tmp_path, monkeypatch, capsys
    ):
        # stop() runs unguarded at the very end of the run (cli.py), so an
        # OSError (a PermissionError from the podman calls) must not escape
        # either: it would mask the agent's exit code.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(f"{openshell}.gateway._kill_podman_service") as kill_service,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=PermissionError("podman access denied"),
            ) as reclaim,
        ):
            backend.stop()

        reclaim.assert_called_once_with(self._ID)
        gateway_stop.assert_called_once_with(keep_podman_service=True)
        kill_service.assert_called_once_with()
        out = capsys.readouterr().out
        assert "Reclaim attempt in stop() failed" in out
        assert "podman access denied" in out
        assert "Leftover sandbox containers may remain untracked" in out
        assert "Gateway stopped" in out
        assert state.read_text() == saved

    def test_a_record_gone_before_the_delete_clears_the_identity(
        self, tmp_path, monkeypatch, capsys
    ):
        # The capture saw the not-found signature: the record was already
        # gone before the delete ran. The delete must not run at all:
        # deleting a confirmed-absent record would surface the CLI's
        # not-found error as a CalledProcessError, a different failure
        # family stop() does not swallow. The identity file is cleared
        # like every other stop path and the teardown proceeds.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=None),
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
        ):
            backend.stop()

        delete_mock.assert_not_called()
        reclaim.assert_not_called()
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        assert not state.exists()
        out = capsys.readouterr().out
        assert "The sandbox record is gone" in out
        assert "Gateway stopped" in out

    def _pending_backend(
        self, tmp_path, monkeypatch, saved, pending_id, containers_confirmed=False
    ):
        state = tmp_path / "state.json"
        state.write_text(saved)
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(state))
        monkeypatch.setenv("HOME", str(tmp_path))
        sidecar = tmp_path / "state.json.pending-reclaim.json"
        sidecar.write_text(
            json.dumps({"sandbox_id": pending_id, "containers_confirmed": containers_confirmed})
            + "\n"
        )
        return create_backend("openshell", harness=mock.Mock()), state, sidecar

    def test_the_deferred_service_kill_fires_before_the_gateway_stopped_log(
        self, tmp_path, monkeypatch
    ):
        # R46-2 regression pin: log.section is a bare print that raises
        # BrokenPipeError on a closed stdout, and stop() runs unguarded at
        # the end of the run - the deferred kill must fire BEFORE the log
        # line so the raise cannot skip it (the kill is the whole point of
        # the teardown this flow reached).
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        def broken_section(msg):
            if msg == "Gateway stopped":
                raise BrokenPipeError()
            log.section(msg)

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={"id": "captured-id", "name": "ci", "phase": "Deleting"},
            ),
            mock.patch(
                f"{openshell}.sandbox.delete", side_effect=RuntimeError("deletion did not finish")
            ),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim: still present"),
            ),
            mock.patch(f"{openshell}.gateway.stop", return_value=True) as gateway_stop,
            mock.patch(f"{openshell}.gateway._kill_podman_service") as kill_service,
            mock.patch(f"{openshell}.log.section", side_effect=broken_section),
        ):
            with pytest.raises(BrokenPipeError):
                backend.stop()

        gateway_stop.assert_called_once_with(keep_podman_service=True)
        kill_service.assert_called_once_with()

    def test_a_survivor_after_a_failed_reclaim_keeps_the_service_and_records_unconfirmed(
        self, tmp_path, monkeypatch, capsys
    ):
        # The plain best-effort route: a stalled delete and a FAILED reclaim
        # drop the obligation before the teardown, the gateway then survives.
        # The survivor re-records the captured id as an UNCONFIRMED obligation
        # (never containers_confirmed=True after a failed reclaim), and the
        # teardown keeps the podman service that the obligation's retry
        # reclaims through - killing it would dead-end every retry with
        # connection refused.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        sidecar = Path(os.environ["AGENTIC_CI_OPENSHELL_STATE"]).with_name(
            "state.json.pending-reclaim.json"
        )
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={"id": "captured-id", "name": "ci", "phase": "Deleting"},
            ),
            mock.patch(
                f"{openshell}.sandbox.delete", side_effect=RuntimeError("deletion did not finish")
            ),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim: still present"),
            ),
            mock.patch(f"{openshell}.gateway.stop", return_value=False) as gateway_stop,
            mock.patch(f"{openshell}.gateway._kill_podman_service") as kill_service,
        ):
            backend.stop()

        gateway_stop.assert_called_once_with(keep_podman_service=True)
        kill_service.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": "captured-id",
            "containers_confirmed": False,
        }
        out = capsys.readouterr().out
        assert "The old gateway survived the teardown" in out
        assert "Leftover sandbox containers may remain untracked" in out

    def test_a_surviving_old_gateway_is_preserved_without_a_raise_in_a_plain_stop(
        self, tmp_path, monkeypatch, capsys
    ):
        # R40-1: the teardown confirms the gateway stopped before any
        # later start() runs, but a plain standalone stop keeps the
        # best-effort contract: a surviving gateway is preserved (flag
        # and sidecar) and logged, never re-raised.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=None),
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.gateway.stop", return_value=False) as gateway_stop,
        ):
            backend.stop()

        delete_mock.assert_not_called()
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        out = capsys.readouterr().out
        assert "The old gateway survived the teardown" in out
        assert "Gateway stopped" not in out
        assert backend._gateway_preserved_for_reclaim is True
        # The teardown ran only with nothing recorded outstanding (the
        # record-gone path confirmed it), so the cleanup is recorded as
        # confirmed; only the gateway lingers (R43-1).
        assert json.loads((tmp_path / "state.json.pending-reclaim.json").read_text()) == {
            "sandbox_id": None,
            "containers_confirmed": True,
        }

    def test_a_surviving_old_gateway_raises_under_strict_reclaim(
        self, tmp_path, monkeypatch, capsys
    ):
        # R40-1: under the strict paths an unconfirmed stop is an
        # unconfirmed outcome: the pending state is kept and the strict
        # stop raises instead of letting setup() start a gateway over
        # the wedged one.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=None),
            mock.patch(f"{openshell}.gateway.stop", return_value=False) as gateway_stop,
            pytest.raises(RuntimeError, match="survived the teardown"),
        ):
            backend.stop(strict_reclaim=True)

        gateway_stop.assert_called_once_with(keep_podman_service=False)
        out = capsys.readouterr().out
        assert "The old gateway survived the teardown" in out
        assert "Gateway stopped" not in out
        assert backend._gateway_preserved_for_reclaim is True
        # The teardown ran only with nothing recorded outstanding (the
        # record-gone path confirmed it), so the cleanup is recorded as
        # confirmed; only the gateway lingers (R43-1).
        assert json.loads((tmp_path / "state.json.pending-reclaim.json").read_text()) == {
            "sandbox_id": None,
            "containers_confirmed": True,
        }

    def test_a_record_gone_before_the_delete_also_reclaims_the_pending_id(
        self, tmp_path, monkeypatch
    ):
        # R40-2: a pending id is an outstanding obligation the record's
        # absence says nothing about, so the record-gone path confirms
        # its containers before clearing the pending state.
        saved = '{"auth_mode": "openai", "harness": "Codex", "image": null}\n'
        backend, state, sidecar = self._pending_backend(
            tmp_path, monkeypatch, saved, "pending-sandbox-id-99"
        )
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=None),
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers", return_value=[]
            ) as reclaim,
        ):
            backend.stop()

        delete_mock.assert_not_called()
        reclaim.assert_called_once_with("pending-sandbox-id-99")
        assert not sidecar.exists()
        assert backend._pending_reclaim_id is None
        assert backend._gateway_preserved_for_reclaim is False
        gateway_stop.assert_called_once_with(keep_podman_service=False)

    def test_a_replacement_record_confirmation_reclaims_the_pending_id_too(
        self, tmp_path, monkeypatch
    ):
        # R40-2: a new sandbox under the same name must not clear an
        # outstanding obligation for the old id. The delete stalls for
        # the replacement id, the reclaim reports for it, and the
        # pending id's containers are confirmed before the pending
        # state clears.
        saved = '{"auth_mode": "openai", "harness": "Codex", "image": null}\n'
        backend, state, sidecar = self._pending_backend(
            tmp_path, monkeypatch, saved, "pending-sandbox-id-99"
        )
        assert backend._gateway_preserved_for_reclaim is True
        openshell = "agentic_ci.backends.openshell"
        replacement = {
            "id": "replacement-sandbox-id-02",
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(replacement)),
            mock.patch(
                f"{openshell}.sandbox.delete",
                side_effect=RuntimeError(
                    "sandbox ci deletion did not finish within 60s;"
                    " last poll: the sandbox was still present"
                ),
            ),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers", return_value=[]
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        assert reclaim.mock_calls == [
            mock.call("replacement-sandbox-id-02"),
            mock.call("pending-sandbox-id-99"),
        ]
        assert not sidecar.exists()
        assert backend._pending_reclaim_id is None
        assert backend._gateway_preserved_for_reclaim is False
        gateway_stop.assert_called_once_with(keep_podman_service=False)

    def test_a_same_id_confirmation_runs_only_one_reclaim(self, tmp_path, monkeypatch):
        # R40-2: the pending id equals the id the flow confirmed (the
        # normal recovery flow), so the containers are reclaimed once,
        # not twice.
        saved = '{"auth_mode": "openai", "harness": "Codex", "image": null}\n'
        backend, state, sidecar = self._pending_backend(tmp_path, monkeypatch, saved, self._ID)
        openshell = "agentic_ci.backends.openshell"
        wedged = {
            "id": self._ID,
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch(
                f"{openshell}.sandbox.delete",
                side_effect=RuntimeError(
                    "sandbox ci deletion did not finish within 60s;"
                    " last poll: the sandbox was still present"
                ),
            ),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers", return_value=[]
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        reclaim.assert_called_once_with(self._ID)
        assert not sidecar.exists()
        assert backend._pending_reclaim_id is None
        assert backend._gateway_preserved_for_reclaim is False
        gateway_stop.assert_called_once_with(keep_podman_service=False)

    def test_a_strict_reclaim_failure_leaves_the_gateway_running(
        self, tmp_path, monkeypatch, capsys
    ):
        # R11-1: the strict abort must not tear down the gateway it failed
        # to clean up: stopping it would destroy the sandbox record (the
        # only surviving attribution of the leftovers), so the wedged
        # record and the leftovers would be permanently unreclaimable. The
        # raise still propagates. R12-2: the strict gate reads the record
        # with the bounded, signature-checked read instead of exists().
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={
                    "id": self._ID,
                    "name": "ci",
                    "workspace": "default",
                    "phase": "Deleting",
                },
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim the stalled sandbox's containers"),
            ),
            pytest.raises(RuntimeError, match="could not reclaim"),
        ):
            backend.stop(strict_reclaim=True)

        exists_mock.assert_not_called()
        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        out = capsys.readouterr().out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out
        assert "Gateway stopped" not in out
        assert state.read_text() == saved

    def test_a_strict_capture_failure_leaves_the_gateway_running(
        self, tmp_path, monkeypatch, capsys
    ):
        # R13-2: a strict read that fails with something other than the
        # not-found signature is unconfirmed, but the bounded delete is now
        # attempted: delete() returns only when its own poll loop sees the
        # not-found signature, so a successful delete would confirm absence.
        # A stall reaches the same unconfirmable-capture outcome the read
        # failure used to give: the 'could not be confirmed' raise (chained
        # from the read failure), the gateway preserved, the identity kept,
        # and the reclaim never attempted (there is no id).
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.gateway._register"),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=RuntimeError("record unreadable"),
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
            pytest.raises(RuntimeError, match="could not be confirmed"),
        ):
            backend.stop(strict_reclaim=True)

        exists_mock.assert_not_called()
        reclaim.assert_not_called()
        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        out = capsys.readouterr().out
        assert "could not read the existing sandbox record: record unreadable" in out
        assert "Sandbox deletion did not finish" in out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out
        assert "Gateway stopped" not in out
        assert state.read_text() == saved

    def test_a_strict_stop_restores_the_registration_and_retries_the_read(
        self, tmp_path, monkeypatch, capsys
    ):
        # R66-2: the teardown removes the CLI registration before the kill,
        # so a surviving gateway's pointer may be missing and the live-port
        # record read fails against a live gateway. The strict stop restores
        # the registration once (idempotent: 'gateway add' overwrites) and
        # retries the read; the retried read decides the normal record flow
        # (the delete/reclaim path with its id), not the unconfirmed delete
        # fallback.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"
        wedged_record = {
            "id": self._ID,
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }

        with (
            mock.patch(f"{openshell}.gateway.is_running", side_effect=[True, False]),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=[RuntimeError("record unreadable"), dict(wedged_record)],
            ) as record,
            mock.patch(f"{openshell}.gateway._register") as register,
            mock.patch(
                f"{openshell}.sandbox.delete",
                side_effect=RuntimeError("deletion did not finish"),
            ),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                return_value=[],
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop(strict_reclaim=True)

        register.assert_called_once_with()
        assert record.call_count == 2
        exists_mock.assert_not_called()
        # The retried read supplied the id: the normal record flow ran, not
        # the unconfirmed delete fallback (which never reclaims).
        reclaim.assert_called_once_with(self._ID)
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        assert backend._gateway_preserved_for_reclaim is False
        out = capsys.readouterr().out
        assert "could not read the existing sandbox record" not in out
        assert "Gateway stopped" in out

    def test_a_strict_stop_with_the_retry_failing_runs_the_unconfirmed_handling(
        self, tmp_path, monkeypatch, capsys
    ):
        # R66-2: both reads fail, so the registration restore is attempted
        # once and the existing unconfirmed handling runs unchanged: the
        # bounded delete with no id, the strict raise chained from the read
        # failure, the gateway preserved, the reclaim never attempted.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", side_effect=[True, False]),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=RuntimeError("record unreadable"),
            ) as record,
            mock.patch(f"{openshell}.gateway._register") as register,
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
            pytest.raises(RuntimeError, match="could not be confirmed"),
        ):
            backend.stop(strict_reclaim=True)

        register.assert_called_once_with()
        assert record.call_count == 2
        exists_mock.assert_not_called()
        reclaim.assert_not_called()
        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        out = capsys.readouterr().out
        assert "could not read the existing sandbox record: record unreadable" in out
        assert "Gateway stopped" not in out
        assert state.read_text() == saved

    @pytest.mark.parametrize(
        "probe_error", [OSError(11), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")]
    )
    def test_a_probe_error_skips_the_restore_and_the_retry_still_runs(
        self, tmp_path, monkeypatch, probe_error
    ):
        # The restore-check probe propagates spawn-level OSError and
        # undecodable output deliberately; inside the read-retry handler
        # it is only the restore check, so an unconfirmed probe skips the
        # restore and the read retry still runs - nothing escapes stop().
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"
        wedged_record = {
            "id": self._ID,
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }

        with (
            mock.patch(
                f"{openshell}.gateway.is_running",
                side_effect=[True, probe_error],
            ),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=[RuntimeError("record unreadable"), dict(wedged_record)],
            ) as record,
            mock.patch(f"{openshell}.gateway._register") as register,
            mock.patch(
                f"{openshell}.sandbox.delete",
                side_effect=RuntimeError("deletion did not finish"),
            ),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                return_value=[],
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop(strict_reclaim=True)

        register.assert_not_called()
        assert record.call_count == 2
        exists_mock.assert_not_called()
        reclaim.assert_called_once_with(self._ID)
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        assert backend._gateway_preserved_for_reclaim is False

    def test_a_strict_stop_with_a_failing_registration_restore_runs_the_unconfirmed_handling(
        self, tmp_path, monkeypatch, capsys
    ):
        # R66-2: the registration restore itself fails (logged, never
        # raised); the read retry still runs and fails, so the retry's
        # error is the unconfirmed read the bounded-delete fallback is
        # chained from.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", side_effect=[True, False]),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=RuntimeError("record unreadable"),
            ) as record,
            mock.patch(
                f"{openshell}.gateway._register",
                side_effect=subprocess.CalledProcessError(1, ["openshell", "gateway", "add"]),
            ) as register,
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
            pytest.raises(RuntimeError, match="could not be confirmed"),
        ):
            backend.stop(strict_reclaim=True)

        register.assert_called_once_with()
        # The retry runs regardless of the restore's outcome (the first
        # failure may have been transient), so the record was read twice.
        assert record.call_count == 2
        exists_mock.assert_not_called()
        reclaim.assert_not_called()
        gateway_stop.assert_not_called()
        out = capsys.readouterr().out
        assert "restoring the CLI registration failed" in out
        assert "could not read the existing sandbox record: record unreadable" in out
        assert state.read_text() == saved

    def test_a_strict_reclaim_interrupt_preserves_the_gateway(self, tmp_path, monkeypatch, capsys):
        # R19-2: an interrupt during the reclaim skips the RuntimeError/
        # OSError handlers, so the preserve must be recorded before the
        # call; stop()'s finally then keeps the gateway (the wedged
        # record is the only attribution of the leftovers) and the
        # KeyboardInterrupt propagates to the caller unchanged.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={
                    "id": self._ID,
                    "name": "ci",
                    "workspace": "default",
                    "phase": "Deleting",
                },
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=KeyboardInterrupt(),
            ),
            pytest.raises(KeyboardInterrupt),
        ):
            backend.stop(strict_reclaim=True)

        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        out = capsys.readouterr().out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out
        assert "Gateway stopped" not in out
        assert state.read_text() == saved

    def test_a_preserved_reclaim_interrupt_keeps_the_gateway(self, tmp_path, monkeypatch, capsys):
        # R19-2: the same interrupt in a standalone stop honoring an
        # earlier preserve: the flag is recorded before the call, so the
        # interrupt propagates out of stop() (the backstop contract) with
        # the gateway kept and the flag set; stop() adds no error of its
        # own.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        backend._gateway_preserved_for_reclaim = True
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={
                    "id": self._ID,
                    "name": "ci",
                    "workspace": "default",
                    "phase": "Deleting",
                },
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=KeyboardInterrupt(),
            ),
            pytest.raises(KeyboardInterrupt),
        ):
            backend.stop()

        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        out = capsys.readouterr().out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out
        assert "Gateway stopped" not in out
        assert state.read_text() == saved

    @pytest.mark.parametrize("mode", ["strict", "preserved"])
    def test_a_confirmed_reclaim_clears_a_pending_preserve_and_tears_down(
        self, mode, tmp_path, monkeypatch, capsys
    ):
        # R19-2: the confirmation clears the pre-set preserve (the
        # reclaim reported, whether it removed containers or found
        # none), so the teardown proceeds in the strict and preserved
        # paths as it does today once the leftovers are confirmed gone.
        backend, state, _ = self._make_backend(tmp_path, monkeypatch)
        backend._gateway_preserved_for_reclaim = True
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={
                    "id": self._ID,
                    "name": "ci",
                    "workspace": "default",
                    "phase": "Deleting",
                },
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                return_value=["openshell-ci-wedged"],
            ) as reclaim,
        ):
            if mode == "strict":
                backend.stop(strict_reclaim=True)
            else:
                backend.stop()

        reclaim.assert_called_once_with(self._ID)
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        assert backend._gateway_preserved_for_reclaim is False
        out = capsys.readouterr().out
        assert "Gateway stopped" in out

    def test_a_none_capture_is_only_logged(self, tmp_path, monkeypatch, capsys):
        # The capture failed (not the not-found signature): the failure is
        # logged, the reclaim is not attempted, the identity is kept, and
        # the gateway still stops.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=RuntimeError("record unreadable"),
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
        ):
            backend.stop()

        reclaim.assert_not_called()
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        out = capsys.readouterr().out
        assert "could not be captured" in out
        assert "Leftover sandbox containers may remain untracked" in out
        assert "Gateway stopped" in out
        assert state.read_text() == saved

    def test_a_permission_error_capture_is_only_logged(self, tmp_path, monkeypatch, capsys):
        # A spawn-level OSError (PermissionError, EAGAIN, ENOMEM) from the id
        # capture must not escape stop() either: stop() runs unguarded at
        # the very end of the run, and an escaping exception would mask the
        # agent's exit code.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=PermissionError("spawn denied"),
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
        ):
            backend.stop()

        reclaim.assert_not_called()
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        out = capsys.readouterr().out
        assert "could not be captured" in out
        assert "Leftover sandbox containers may remain untracked" in out
        assert "Gateway stopped" in out
        assert state.read_text() == saved

    def test_a_strict_abort_preserves_the_gateway_through_the_backstop(
        self, tmp_path, monkeypatch, capsys
    ):
        # R12-1(a): the real callers (cli.py, the skill session) run a
        # best-effort stop() right after the strict abort raises. That
        # backstop must not tear the gateway down while its reclaim also
        # cannot confirm the leftovers are gone: the wedged record is the
        # only surviving attribution of the leftovers.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"
        wedged = {
            "id": self._ID,
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim the stalled sandbox's containers"),
            ),
            pytest.raises(RuntimeError, match="could not reclaim"),
        ):
            backend.stop(strict_reclaim=True)

        assert backend._gateway_preserved_for_reclaim is True
        gateway_stop.assert_not_called()
        capsys.readouterr()

        # The automatic best-effort backstop: the reclaim fails again.
        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim the stalled sandbox's containers"),
            ),
        ):
            backend.stop()

        gateway_stop.assert_not_called()
        out = capsys.readouterr().out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out
        assert "Gateway stopped" not in out
        # The preserve decision survives the backstop.
        assert backend._gateway_preserved_for_reclaim is True
        assert state.read_text() == saved

    def test_a_backstop_whose_reclaim_succeeds_tears_the_gateway_down(
        self, tmp_path, monkeypatch, capsys
    ):
        # R12-1(b): the strict abort raises; the automatic best-effort
        # backstop's reclaim then succeeds, so the teardown proceeds and
        # the preserve flag clears.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"
        wedged = {
            "id": self._ID,
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim the stalled sandbox's containers"),
            ),
            pytest.raises(RuntimeError, match="could not reclaim"),
        ):
            backend.stop(strict_reclaim=True)

        assert backend._gateway_preserved_for_reclaim is True
        gateway_stop.assert_not_called()
        capsys.readouterr()

        # The backstop's reclaim confirms the leftovers are gone.
        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers", return_value=[]
            ) as reclaim,
        ):
            backend.stop()

        reclaim.assert_called_once_with(self._ID)
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        assert backend._gateway_preserved_for_reclaim is False
        out = capsys.readouterr().out
        assert "The stalled sandbox left no containers behind." in out
        assert "Gateway stopped" in out

    def test_a_standalone_stop_without_the_flag_tears_down_on_reclaim_failure(
        self, tmp_path, monkeypatch, capsys
    ):
        # R12-1(c): without a preserve a strict stop recorded earlier, a
        # reclaim failure in a plain standalone stop() keeps today's
        # best-effort teardown: logged, never re-raised, gateway stopped.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={
                    "id": self._ID,
                    "name": "ci",
                    "workspace": "default",
                    "phase": "Deleting",
                },
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(f"{openshell}.gateway._kill_podman_service") as kill_service,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim the stalled sandbox's containers"),
            ),
        ):
            backend.stop()

        assert backend._gateway_preserved_for_reclaim is False
        gateway_stop.assert_called_once_with(keep_podman_service=True)
        kill_service.assert_called_once_with()
        out = capsys.readouterr().out
        assert "Gateway stopped" in out

    def test_a_strict_not_found_read_proceeds_to_teardown(self, tmp_path, monkeypatch, capsys):
        # R12-2: a confirmed not-found read under strict_reclaim means the
        # sandbox is gone: the identity is cleared like every other stop
        # path, the preserve flag is cleared, and the teardown proceeds.
        # The outstanding obligation recorded by the earlier strict stop
        # was already confirmed (only the gateway lingers), so the
        # confirmed-gone record needs no reclaim and the teardown proceeds.
        state = tmp_path / "state.json"
        state.write_text('{"auth_mode": "openai", "harness": "Codex", "image": null}\n')
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(state))
        monkeypatch.setenv("HOME", str(tmp_path))
        sidecar = tmp_path / "state.json.pending-reclaim.json"
        sidecar.write_text(
            '{"sandbox_id": "pending-sandbox-id-99", "containers_confirmed": true}\n'
        )
        backend = create_backend("openshell", harness=mock.Mock())
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=False) as exists_mock,
            mock.patch(f"{openshell}.sandbox.record", return_value=None),
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop(strict_reclaim=True)

        exists_mock.assert_not_called()
        reclaim.assert_not_called()
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        assert not state.exists()
        assert not sidecar.exists()
        assert backend._gateway_preserved_for_reclaim is False
        out = capsys.readouterr().out
        assert "No sandbox to stop" in out
        assert "Gateway stopped" in out

    def test_a_flag_honoring_standalone_run_preserves_the_gateway_on_an_unconfirmed_read(
        self, tmp_path, monkeypatch, capsys
    ):
        # R13-2: a standalone stop() honoring a preserve an earlier strict
        # stop recorded keeps the gateway on an unconfirmed read: the bounded
        # delete is attempted (a successful delete would confirm absence),
        # and a stall preserves the gateway: logged, never re-raised, the
        # identity and the record stay.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        backend._gateway_preserved_for_reclaim = True
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.gateway._register"),
            mock.patch(f"{openshell}.sandbox.exists", return_value=False) as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=RuntimeError("gateway down"),
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        exists_mock.assert_not_called()
        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        assert state.read_text() == saved
        out = capsys.readouterr().out
        assert "could not read the existing sandbox record: gateway down" in out
        assert "Sandbox deletion did not finish" in out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out
        assert "Gateway stopped" not in out

    def test_a_preserved_stop_on_a_dead_gateway_raises_and_keeps_the_flag(
        self, tmp_path, monkeypatch, capsys
    ):
        # The gateway died during the recovery, so the backstop's bounded
        # delete fails outright: the CalledProcessError propagates out of
        # stop() (a different failure family, caught nowhere here) while the
        # preserve flag stays set and the gateway is not torn down. That is
        # exactly why the interrupted callers use stop_quietly(): the error
        # must not replace the run's cancellation outcome.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        backend._gateway_preserved_for_reclaim = True
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.gateway._register"),
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=RuntimeError("gateway down"),
            ),
            mock.patch(
                f"{openshell}.sandbox.delete",
                side_effect=subprocess.CalledProcessError(
                    1, ["openshell", "sandbox", "delete", "ci"]
                ),
            ) as delete,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers"),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            with pytest.raises(subprocess.CalledProcessError):
                backend.stop()

        delete.assert_called_once_with()
        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        out = capsys.readouterr().out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out

    def test_a_preserved_run_with_a_failed_probe_and_a_working_read_runs_the_delete(
        self, tmp_path, monkeypatch, capsys
    ):
        # R13-1: a failed status probe must not tear down a preserved
        # gateway, even by the else branch. The bounded record read works,
        # the delete flow runs with its id, and on the reclaim failure the
        # flag-honoring standalone stop preserves the gateway as today.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        backend._gateway_preserved_for_reclaim = True
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={
                    "id": self._ID,
                    "name": "ci",
                    "workspace": "default",
                    "phase": "Deleting",
                },
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim the stalled sandbox's containers"),
            ) as reclaim,
        ):
            backend.stop()

        exists_mock.assert_not_called()
        reclaim.assert_called_once_with(self._ID)
        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        assert state.read_text() == saved
        out = capsys.readouterr().out
        assert "the gateway status probe failed; using the bounded record read instead" in out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out
        assert "Gateway stopped" not in out

    def test_a_preserved_run_with_a_failed_probe_read_and_delete_tears_down(
        self, tmp_path, monkeypatch, capsys
    ):
        # R13-1 + R13-2: a failed status probe and a failed record read are
        # not a dead gateway either. The bounded delete runs with no id and
        # succeeds (its poll loop saw the not-found signature), so absence
        # is confirmed. The outstanding obligation the earlier strict stop
        # recorded is an outstanding id, so its containers are reclaimed
        # (confirmed) before the identity and the pending state clear and
        # the teardown proceeds.
        state = tmp_path / "state.json"
        state.write_text('{"auth_mode": "openai", "harness": "Codex", "image": null}\n')
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(state))
        monkeypatch.setenv("HOME", str(tmp_path))
        sidecar = tmp_path / "state.json.pending-reclaim.json"
        sidecar.write_text(
            '{"sandbox_id": "pending-sandbox-id-99", "containers_confirmed": false}\n'
        )
        backend = create_backend("openshell", harness=mock.Mock())
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.gateway._register"),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=RuntimeError("gateway down"),
            ),
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                return_value=[],
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        exists_mock.assert_not_called()
        delete_mock.assert_called_once_with()
        reclaim.assert_called_once_with("pending-sandbox-id-99")
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        assert backend._gateway_preserved_for_reclaim is False
        assert not sidecar.exists()
        assert not state.exists()
        out = capsys.readouterr().out
        assert "could not read the existing sandbox record: gateway down" in out
        assert "Sandbox deleted" in out
        assert "Gateway stopped" in out

    def test_a_preserved_run_with_a_failed_probe_read_and_a_stalled_delete_preserves(
        self, tmp_path, monkeypatch, capsys
    ):
        # R13-2: a failed probe and a failed record read, then a stalled
        # delete: absence still cannot be confirmed, so the standalone
        # flag-honoring stop preserves the gateway (never re-raises) and
        # keeps the identity.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        backend._gateway_preserved_for_reclaim = True
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.gateway._register"),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=RuntimeError("gateway down"),
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        exists_mock.assert_not_called()
        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        assert state.read_text() == saved
        out = capsys.readouterr().out
        assert "could not read the existing sandbox record: gateway down" in out
        assert "Sandbox deletion did not finish" in out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out
        assert "Gateway stopped" not in out

    def test_a_strict_run_with_a_failed_probe_read_and_a_stalled_delete_raises(
        self, tmp_path, monkeypatch, capsys
    ):
        # R13-2: a failed probe and a failed record read, then a stalled
        # delete: absence still cannot be confirmed, so the strict stop
        # raises the 'could not be confirmed' error and the gateway is
        # preserved.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.gateway._register"),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                side_effect=RuntimeError("gateway down"),
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            pytest.raises(RuntimeError, match="could not be confirmed"),
        ):
            backend.stop(strict_reclaim=True)

        exists_mock.assert_not_called()
        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        assert state.read_text() == saved
        out = capsys.readouterr().out
        assert "could not read the existing sandbox record: gateway down" in out
        assert "Sandbox deletion did not finish" in out
        assert "Gateway left running with the wedged record for a retry to reclaim" in out
        assert "Gateway stopped" not in out

    def test_a_strict_run_with_a_working_read_after_a_failed_probe_runs_the_delete(
        self, tmp_path, monkeypatch, capsys
    ):
        # R13-1: even a failed probe does not skip the bounded record read
        # under strict: a read that returns a dict proceeds to the delete
        # flow with its id.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={
                    "id": self._ID,
                    "name": "ci",
                    "workspace": "default",
                    "phase": "Deleting",
                },
            ),
            mock.patch.object(sandbox, "_run", side_effect=self._hung_run),
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 20))),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim the stalled sandbox's containers"),
            ) as reclaim,
            pytest.raises(RuntimeError, match="could not reclaim"),
        ):
            backend.stop(strict_reclaim=True)

        exists_mock.assert_not_called()
        reclaim.assert_called_once_with(self._ID)
        gateway_stop.assert_not_called()
        assert backend._gateway_preserved_for_reclaim is True
        assert state.read_text() == saved
        out = capsys.readouterr().out
        assert "the gateway status probe failed; using the bounded record read instead" in out

    def test_a_plain_standalone_run_with_a_dead_probe_tears_down_unchanged(
        self, tmp_path, monkeypatch, capsys
    ):
        # R13-1: neither strict nor preserved, today's behavior is kept
        # byte-identical: a False status probe means no sandbox work at
        # all, the identity is cleared and the gateway is torn down.
        backend, state, saved = self._make_backend(tmp_path, monkeypatch)
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists") as exists_mock,
            mock.patch(f"{openshell}.sandbox.record") as record_mock,
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        exists_mock.assert_not_called()
        record_mock.assert_not_called()
        delete_mock.assert_not_called()
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        assert not state.exists()
        assert backend._gateway_preserved_for_reclaim is False
        out = capsys.readouterr().out
        assert "No sandbox to stop" in out
        assert "Gateway stopped" in out

    def test_a_preserved_stop_with_a_dead_gateway_settles_the_pending_reclaim(
        self, tmp_path, monkeypatch, capsys
    ):
        # R42-1: the preserve the previous stop() recorded was written
        # after it unregistered the CLI entry, so the next confirmation sees
        # is_running() False on a dead process. The port re-check settles
        # the pending obligation directly (the podman store needs no
        # gateway): the record read and the delete are never attempted, the
        # reclaim runs with the saved id, the pending state clears, and the
        # teardown proceeds as a confirmed stop.
        saved = '{"auth_mode": "openai", "harness": "Codex", "image": null}\n'
        backend, state, sidecar = self._pending_backend(
            tmp_path, monkeypatch, saved, "pending-sandbox-id-99"
        )
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=False) as port_check,
            mock.patch(f"{openshell}.sandbox.record") as record_mock,
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                return_value=["openshell-sandbox-abc"],
            ) as reclaim,
        ):
            backend.stop()

        port_check.assert_called_once_with(gateway.GATEWAY_PORT)
        record_mock.assert_not_called()
        delete_mock.assert_not_called()
        reclaim.assert_called_once_with("pending-sandbox-id-99")
        assert not sidecar.exists()
        assert not state.exists()
        assert backend._pending_reclaim_id is None
        assert backend._gateway_preserved_for_reclaim is False
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        # A fresh backend starts with the flag clear (the sidecar is gone).
        fresh = create_backend("openshell", harness=mock.Mock())
        assert fresh._gateway_preserved_for_reclaim is False
        out = capsys.readouterr().out
        assert "Stopped and removed the pending sandbox's containers" in out
        assert "No sandbox to stop" in out
        assert "Gateway stopped" in out

    def test_a_preserved_stop_with_a_dead_gateway_and_a_confirmed_marker_just_clears(
        self, tmp_path, monkeypatch
    ):
        # R42-1/R43-1: the same dead-gateway confirmation with a confirmed
        # plain preserve marker (no saved id, the cleanup already
        # confirmed; only the gateway lingers) needs no reclaim: the
        # pending state is just cleared and the teardown proceeds; the
        # record read and the delete are never attempted. (An unconfirmed
        # marker with no id is the unresolvable case instead, see
        # TestPendingReclaim.)
        saved = '{"auth_mode": "openai", "harness": "Codex", "image": null}\n'
        backend, state, sidecar = self._pending_backend(
            tmp_path, monkeypatch, saved, None, containers_confirmed=True
        )
        openshell = "agentic_ci.backends.openshell"
        assert backend._pending_reclaim_id is None
        assert backend._pending_reclaim_confirmed is True
        assert backend._gateway_preserved_for_reclaim is True

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=False),
            mock.patch(f"{openshell}.sandbox.record") as record_mock,
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
        ):
            backend.stop()

        record_mock.assert_not_called()
        delete_mock.assert_not_called()
        reclaim.assert_not_called()
        assert not sidecar.exists()
        assert not state.exists()
        assert backend._gateway_preserved_for_reclaim is False
        gateway_stop.assert_called_once_with(keep_podman_service=False)

    def test_a_strict_preserved_stop_with_a_dead_gateway_and_a_failing_reclaim_preserves(
        self, tmp_path, monkeypatch, capsys
    ):
        # R42-1: the same dead-gateway confirmation, but the reclaim cannot
        # confirm the containers are gone: the pending state (flag +
        # sidecar) is preserved and a strict stop raises. The record read
        # and the delete are never attempted, and the teardown is skipped
        # so the driver-socket record the reclaim needs stays.
        saved = '{"auth_mode": "openai", "harness": "Codex", "image": null}\n'
        backend, state, sidecar = self._pending_backend(
            tmp_path, monkeypatch, saved, "pending-sandbox-id-99"
        )
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=False),
            mock.patch(f"{openshell}.sandbox.record") as record_mock,
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim the stalled sandbox's containers"),
            ) as reclaim,
            pytest.raises(RuntimeError, match="could not be confirmed reclaimed"),
        ):
            backend.stop(strict_reclaim=True)

        record_mock.assert_not_called()
        delete_mock.assert_not_called()
        reclaim.assert_called_once_with("pending-sandbox-id-99")
        assert sidecar.exists()
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": "pending-sandbox-id-99",
            "containers_confirmed": False,
        }
        assert backend._gateway_preserved_for_reclaim is True
        gateway_stop.assert_not_called()
        out = capsys.readouterr().out
        assert "the pending containers could not be confirmed gone" in out

    def test_a_preserved_stop_with_a_dead_gateway_and_a_failing_reclaim_keeps_best_effort(
        self, tmp_path, monkeypatch, capsys
    ):
        # R42-1 (non-strict): the same failure outside a strict run keeps
        # the pending state and preserves the gateway instead of raising,
        # like every other unconfirmed reclaim on a standalone stop.
        saved = '{"auth_mode": "openai", "harness": "Codex", "image": null}\n'
        backend, state, sidecar = self._pending_backend(
            tmp_path, monkeypatch, saved, "pending-sandbox-id-99"
        )
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=False),
            mock.patch(f"{openshell}.sandbox.record") as record_mock,
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim the stalled sandbox's containers"),
            ) as reclaim,
        ):
            backend.stop()

        record_mock.assert_not_called()
        delete_mock.assert_not_called()
        reclaim.assert_called_once_with("pending-sandbox-id-99")
        assert sidecar.exists()
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": "pending-sandbox-id-99",
            "containers_confirmed": False,
        }
        assert backend._gateway_preserved_for_reclaim is True
        gateway_stop.assert_not_called()

    def test_a_preserved_stop_with_a_live_gateway_runs_the_record_read(self, tmp_path, monkeypatch):
        # R42-1: a live port keeps the existing flow unchanged: the record
        # read decides, exactly like before the port pre-check.
        saved = '{"auth_mode": "openai", "harness": "Codex", "image": null}\n'
        backend, state, sidecar = self._pending_backend(
            tmp_path, monkeypatch, saved, "pending-sandbox-id-99"
        )
        openshell = "agentic_ci.backends.openshell"

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True) as port_check,
            mock.patch(f"{openshell}.sandbox.record", return_value=None) as record_mock,
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers", return_value=[]
            ) as reclaim,
        ):
            backend.stop()

        port_check.assert_called_once_with(gateway.GATEWAY_PORT)
        record_mock.assert_called_once_with()
        delete_mock.assert_not_called()
        # The record-gone path confirms the pending id before clearing.
        reclaim.assert_called_once_with("pending-sandbox-id-99")
        assert not sidecar.exists()
        assert backend._gateway_preserved_for_reclaim is False
        gateway_stop.assert_called_once_with(keep_podman_service=False)


GO = SandboxProfile(toolchains={"go": "auto", "shfmt": "3.12.0"})
_RESULTS = (
    toolchains.ToolchainResult("go", "auto", "1.26.5", "a" * 64, "installed"),
    toolchains.ToolchainResult("shfmt", "3.12.0", "", "", "failed", "shfmt: checksum mismatch"),
)
_ENV = toolchains.ToolchainEnv(path=("/sandbox/.local/toolchains/go-1.26.5/go/bin",))


class TestToolchainProvisioning:
    """setup() provisions toolchains after the workdir upload, and only with toolchains."""

    def _setup(self, backend, tmp_path, monkeypatch, *, exists=False, saved=None):
        state = tmp_path / "state.json"
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(state))
        if saved is not None:
            state.write_text(json.dumps(saved, sort_keys=True) + "\n")
        backend.workdir = str(tmp_path / "work")
        backend.harness.auth_mode_for_env.return_value = "openai"
        backend.harness.name = "Codex"
        openshell = "agentic_ci.backends.openshell"
        with (
            mock.patch(f"{openshell}.provider") as provider,
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=exists),
            mock.patch(f"{openshell}.sandbox.create") as create,
            mock.patch(f"{openshell}.sandbox.delete") as delete,
            mock.patch(f"{openshell}.sandbox.upload") as upload,
            # A present, Ready-phase record: reuse proceeds as before.
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={
                    "id": "ready-record",
                    "name": "ci",
                    "workspace": "default",
                    "phase": "Ready",
                },
            ),
            mock.patch(f"{openshell}.toolchains.provision") as provision,
            _phase_steps() as steps,
            mock.patch.object(backend, "_run_setup_steps") as setup_steps,
            mock.patch.object(backend, "_upload_sandbox_config") as upload_config,
            mock.patch.object(backend, "_write_environment") as write_environment,
        ):
            provision.return_value = toolchains.Provisioned(results=_RESULTS, env=_ENV)
            for name, part in [
                ("create", create),
                ("delete", delete),
                ("run_setup_steps", setup_steps),
                ("upload", upload),
                ("provision", provision),
                ("write_environment", write_environment),
                ("upload_config", upload_config),
            ]:
                steps.attach_mock(part, name)
            provider.provider_exists.return_value = exists
            provider.auth_mode.return_value = "openai"
            provider.requires_provider.return_value = True
            provider.credential_fingerprint.return_value = None
            provider.ensure_auth_mode_profile.return_value = False
            provider.provider_env_vars.side_effect = openshell_provider.provider_env_vars
            backend.setup()
        return [c[0] for c in steps.mock_calls], provision, state

    def test_order_create_upload_provision_config(self, tmp_path, monkeypatch):
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=GO)
        backend.run_dir = tmp_path / "_run"
        names, provision, _ = self._setup(backend, tmp_path, monkeypatch)
        assert names == [
            "create",
            "find_main_process",
            "run_setup_steps",
            "upload",
            "provision",
            "write_environment",
            "upload_config",
        ]
        args, kwargs = provision.call_args
        assert args == (GO.toolchains,)
        assert kwargs["workdir"] == tmp_path / "work"
        assert isinstance(kwargs["installer"], OpenShellInstaller)
        assert backend.toolchain_env == _ENV
        assert backend.toolchain_results == _RESULTS
        assert json.loads((tmp_path / "_run" / "toolchains.json").read_text()) == [
            r.to_dict() for r in _RESULTS
        ]

    def test_failures_are_logged_and_setup_continues(self, tmp_path, monkeypatch, capsys):
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=GO)
        self._setup(backend, tmp_path, monkeypatch)
        assert "WARNING: 1 toolchain(s) not provisioned; the run continues" in (
            capsys.readouterr().out
        )

    def test_without_run_dir_nothing_is_written(self, tmp_path, monkeypatch):
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=GO)
        monkeypatch.chdir(tmp_path)
        with mock.patch.object(toolchains, "write_results") as write_results:
            self._setup(backend, tmp_path, monkeypatch)
        write_results.assert_not_called()
        assert list(tmp_path.rglob("toolchains.json")) == []

    def test_a_new_sandbox_records_its_toolchains_on_the_host(self, tmp_path, monkeypatch):
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=GO)
        _, provision, state = self._setup(backend, tmp_path, monkeypatch)
        # Nothing recorded yet: the installer trusts no marker in a new sandbox.
        assert provision.call_args.kwargs["installer"].recorded == {}
        saved = json.loads(state.read_text())
        # Only what was installed; the failed shfmt is not recorded.
        assert saved["toolchains"] == {"/sandbox/.local/toolchains/go-1.26.5": "a" * 64}
        assert openshell_backend._identity_fields(saved) == openshell_backend._sandbox_identity(
            "Codex", None, "openai", profile=GO
        )

    def test_a_reused_sandbox_trusts_only_the_host_record(self, tmp_path, monkeypatch):
        saved = _profile_identity("Codex", None, "openai", GO)
        saved["toolchains"] = {
            "/sandbox/.local/toolchains/go-1.26.4": "b" * 64,
            "/sandbox/.local/toolchains/go-1.26.5": "c" * 64,
            "/elsewhere/go": "d" * 64,
            "/sandbox/.local/toolchains/bad": "not hex",
        }
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=GO)
        names, provision, state = self._setup(
            backend, tmp_path, monkeypatch, exists=True, saved=saved
        )
        assert "create" not in names and "delete" not in names
        assert provision.call_args.kwargs["installer"].recorded == {
            "/sandbox/.local/toolchains/go-1.26.4": "b" * 64,
            "/sandbox/.local/toolchains/go-1.26.5": "c" * 64,
        }
        after = json.loads(state.read_text())
        assert after["toolchains"] == {
            "/sandbox/.local/toolchains/go-1.26.4": "b" * 64,
            "/sandbox/.local/toolchains/go-1.26.5": "a" * 64,
        }
        assert after["main_process"] == saved["main_process"]

    def test_a_failed_install_drops_its_record(self, tmp_path, monkeypatch):
        saved = _profile_identity("Codex", None, "openai", GO)
        saved["toolchains"] = {"/sandbox/.local/toolchains/go-1.26.5": "a" * 64}
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=GO)
        failed = toolchains.ToolchainResult("go", "auto", "1.26.5", "a" * 64, "failed", "x")
        with mock.patch.object(
            toolchains,
            "provision",
            return_value=toolchains.Provisioned(results=(failed,), env=toolchains.ToolchainEnv()),
        ):
            backend._provision_toolchains(openshell_backend._toolchain_records(saved))
        assert backend._toolchain_records == {}

    def test_a_profile_without_toolchains_records_none(self, tmp_path, monkeypatch):
        backend = create_backend(
            "openshell", harness=mock.Mock(), sandbox_profile=SandboxProfile(egress=("npm",))
        )
        _, _, state = self._setup(backend, tmp_path, monkeypatch)
        assert "toolchains" not in json.loads(state.read_text())

    @pytest.mark.parametrize("profile", [None, SandboxProfile(egress=("npm",))])
    def test_no_toolchains_no_provisioning(self, tmp_path, monkeypatch, profile):
        kwargs = {} if profile is None else {"sandbox_profile": profile}
        backend = create_backend("openshell", harness=mock.Mock(), **kwargs)
        backend.run_dir = tmp_path / "_run"
        names, provision, _ = self._setup(backend, tmp_path, monkeypatch)
        provision.assert_not_called()
        assert "provision" not in names
        assert not backend.toolchain_env
        assert not (tmp_path / "_run").exists()

    def test_a_reused_sandbox_provisions_after_the_agent_switch(self, tmp_path, monkeypatch):
        saved = _profile_identity("Codex", None, "openai", GO)
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=GO)
        names, provision, _ = self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved)
        assert "create" not in names and "upload" not in names
        assert names.index("provision") > names.index("wait_for_provider_env")
        provision.assert_called_once()
        assert backend.toolchain_env == _ENV

    def test_changed_toolchains_recreate_the_sandbox(self, tmp_path, monkeypatch):
        old = SandboxProfile(toolchains={"go": "1.26.4"})
        saved = _profile_identity("Codex", None, "openai", old)
        saved["toolchains"] = {"/sandbox/.local/toolchains/go-1.26.4": "b" * 64}
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=GO)
        names, provision, state = self._setup(
            backend, tmp_path, monkeypatch, exists=True, saved=saved
        )
        assert names[:2] == ["delete", "create"]
        after = json.loads(state.read_text())
        assert after["profile_hash"] == profile_hash(GO)
        # The old sandbox's record does not carry over to the new one.
        assert provision.call_args.kwargs["installer"].recorded == {}
        assert after["toolchains"] == {"/sandbox/.local/toolchains/go-1.26.5": "a" * 64}


def _agent_harness():
    harness = mock.Mock()
    harness.build_args.return_value = ["agent"]
    harness.auth_mode_for_env.return_value = "openai"
    return harness


class TestToolchainResultsAfterRun:
    """run() rewrites _run/toolchains.json after the workdir download."""

    def _run(self, backend, tmp_path, forge):
        def download(sandbox_path, local_dest):
            if forge:
                path = tmp_path / "_run" / "toolchains.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('[{"name": "go", "status": "installed", "reason": "forged"}]')

        with (
            mock.patch.object(backend, "_write_env_script"),
            mock.patch.object(backend, "_process_stream", return_value=(0, True)),
            mock.patch.object(backend, "_wait_for_otel_flush"),
            mock.patch("agentic_ci.backends.openshell.sandbox.exec_cmd_streaming"),
            mock.patch("agentic_ci.backends.openshell.sandbox.download", side_effect=download),
        ):
            return backend.run("prompt", "model")

    def test_a_forged_record_from_the_sandbox_is_replaced(self, tmp_path):
        backend = create_backend(
            "openshell", harness=_agent_harness(), workdir=str(tmp_path), sandbox_profile=GO
        )
        backend.run_dir = tmp_path / "_run"
        backend.toolchain_results = _RESULTS
        self._run(backend, tmp_path, forge=True)
        assert json.loads((tmp_path / "_run" / "toolchains.json").read_text()) == [
            r.to_dict() for r in _RESULTS
        ]

    def test_also_when_the_download_fails(self, tmp_path):
        backend = create_backend(
            "openshell", harness=_agent_harness(), workdir=str(tmp_path), sandbox_profile=GO
        )
        backend.run_dir = tmp_path / "_run"
        backend.toolchain_results = _RESULTS
        error = subprocess.CalledProcessError(1, ["openshell"])

        def download(sandbox_path, local_dest):
            (tmp_path / "_run").mkdir(exist_ok=True)
            (tmp_path / "_run" / "toolchains.json").write_text("forged")
            raise error

        with (
            mock.patch.object(backend, "_write_env_script"),
            mock.patch.object(backend, "_process_stream", return_value=(0, True)),
            mock.patch.object(backend, "_wait_for_otel_flush"),
            mock.patch("agentic_ci.backends.openshell.sandbox.exec_cmd_streaming"),
            mock.patch("agentic_ci.backends.openshell.sandbox.download", side_effect=download),
        ):
            with pytest.raises(subprocess.CalledProcessError):
                backend.run("prompt", "model")
        assert json.loads((tmp_path / "_run" / "toolchains.json").read_text()) == [
            r.to_dict() for r in _RESULTS
        ]

    def test_a_symlinked_run_dir_is_not_written_through(self, tmp_path, capsys):
        backend = create_backend(
            "openshell", harness=_agent_harness(), workdir=str(tmp_path / "w"), sandbox_profile=GO
        )
        outside = tmp_path / "outside"
        outside.mkdir()
        (tmp_path / "w").mkdir()
        (tmp_path / "w" / "_run").symlink_to(outside)
        backend.run_dir = tmp_path / "w" / "_run"
        backend.toolchain_results = _RESULTS
        backend._write_toolchain_results()
        assert list(outside.iterdir()) == []
        assert "run directory is a symlink" in capsys.readouterr().out

    def _run_with(self, backend, download, rc=7):
        with (
            mock.patch.object(backend, "_write_env_script"),
            mock.patch.object(backend, "_process_stream", return_value=(rc, False)),
            mock.patch.object(backend, "_wait_for_otel_flush"),
            mock.patch("agentic_ci.backends.openshell.sandbox.exec_cmd_streaming"),
            mock.patch("agentic_ci.backends.openshell.sandbox.download", side_effect=download),
        ):
            return backend.run("prompt", "model")

    def _backend(self, tmp_path):
        backend = create_backend(
            "openshell", harness=_agent_harness(), workdir=str(tmp_path), sandbox_profile=GO
        )
        backend.run_dir = tmp_path / "_run"
        backend.toolchain_results = _RESULTS
        return backend

    def test_a_directory_left_at_the_path_is_replaced(self, tmp_path):
        backend = self._backend(tmp_path)

        def download(sandbox_path, local_dest):
            planted = tmp_path / "_run" / "toolchains.json" / "nested"
            planted.mkdir(parents=True)
            (planted / "file").write_text("x")

        assert self._run_with(backend, download) == 7
        assert json.loads((tmp_path / "_run" / "toolchains.json").read_text()) == [
            r.to_dict() for r in _RESULTS
        ]

    def test_a_symlink_left_at_the_path_is_not_written_through(self, tmp_path):
        backend = self._backend(tmp_path)
        outside = tmp_path / "outside.json"
        outside.write_text("keep")

        def download(sandbox_path, local_dest):
            (tmp_path / "_run").mkdir()
            (tmp_path / "_run" / "toolchains.json").symlink_to(outside)

        assert self._run_with(backend, download) == 7
        path = tmp_path / "_run" / "toolchains.json"
        assert not path.is_symlink()
        assert json.loads(path.read_text()) == [r.to_dict() for r in _RESULTS]
        assert outside.read_text() == "keep"

    def test_a_run_dir_left_as_a_file_is_replaced_by_a_directory(self, tmp_path, capsys):
        backend = self._backend(tmp_path)

        def download(sandbox_path, local_dest):
            (tmp_path / "_run").write_text("not a directory")

        assert self._run_with(backend, download) == 7
        assert "run directory was not a directory after the download" in capsys.readouterr().out
        assert json.loads((tmp_path / "_run" / "toolchains.json").read_text()) == [
            r.to_dict() for r in _RESULTS
        ]

    def test_a_run_dir_left_as_a_symlink_is_replaced_and_its_target_untouched(self, tmp_path):
        backend = self._backend(tmp_path)
        forged_dir = tmp_path / "forged"
        forged_dir.mkdir()
        for name in ("toolchains.json", "sandbox-validation.json"):
            (forged_dir / name).write_text("forged")

        def download(sandbox_path, local_dest):
            (tmp_path / "_run").symlink_to(forged_dir)

        assert self._run_with(backend, download) == 7
        run_dir = tmp_path / "_run"
        assert run_dir.is_dir() and not run_dir.is_symlink()
        assert sorted(p.name for p in run_dir.iterdir()) == ["toolchains.json"]
        assert json.loads((run_dir / "toolchains.json").read_text()) == [
            r.to_dict() for r in _RESULTS
        ]
        # Nothing was written or removed through the link.
        assert {p.name: p.read_text() for p in forged_dir.iterdir()} == {
            "toolchains.json": "forged",
            "sandbox-validation.json": "forged",
        }

    def test_a_run_dir_that_cannot_be_replaced_writes_nothing(self, tmp_path, capsys):
        backend = self._backend(tmp_path)

        def download(sandbox_path, local_dest):
            (tmp_path / "_run").write_text("not a directory")

        with mock.patch.object(Path, "mkdir", side_effect=PermissionError("denied")):
            assert self._run_with(backend, download) == 7
        out = capsys.readouterr().out
        assert "run directory could not be restored; run records not written" in out
        assert not (tmp_path / "_run").exists()

    def test_a_failed_rewrite_does_not_hide_the_download_error(self, tmp_path, capsys):
        backend = self._backend(tmp_path)
        error = subprocess.CalledProcessError(1, ["openshell"])

        def download(sandbox_path, local_dest):
            raise error

        with (
            mock.patch.object(toolchains, "write_results", side_effect=PermissionError("denied")),
            pytest.raises(subprocess.CalledProcessError) as raised,
        ):
            self._run_with(backend, download)
        assert raised.value is error
        out = capsys.readouterr().out
        assert "WARNING: toolchains.json could not be written" in out
        assert "toolchains.json write error: PermissionError" in out

    @pytest.mark.parametrize("profile", [None, SandboxProfile(egress=("npm",))])
    def test_without_toolchains_the_download_is_left_alone(self, tmp_path, profile):
        kwargs = {} if profile is None else {"sandbox_profile": profile}
        backend = create_backend(
            "openshell", harness=_agent_harness(), workdir=str(tmp_path), **kwargs
        )
        backend.run_dir = tmp_path / "_run"
        with mock.patch.object(toolchains, "write_results") as write_results:
            self._run(backend, tmp_path, forge=False)
        write_results.assert_not_called()
        assert not (tmp_path / "_run").exists()


_SANDBOX_EXEC = [
    "openshell",
    "sandbox",
    "exec",
    "--name",
    "ci",
    "--no-tty",
    "--no-login-shell",
    "--",
]
_PYTHON = ["/usr/bin/python3", "-I", "-S", "-c"]
_EXEC_PYTHON = _SANDBOX_EXEC + _PYTHON


def _fake_time(clock=None):
    """A stand-in for the ``time`` module as ``sandbox`` sees it.

    The process-wide ``time`` module is left alone, so nothing else (a
    pytest-timeout thread, say) consumes the fake ticks.
    """
    ticks = iter(clock if clock is not None else range(0, 1000, 2))
    return mock.Mock(monotonic=mock.Mock(side_effect=lambda: next(ticks)), sleep=mock.Mock())


class TestMainProcess:
    def test_record_round_trip(self):
        assert MAIN.to_record() == {"pid": 19, "start_time": 214392511}
        assert sandbox.MainProcess.from_record(MAIN.to_record()) == MAIN

    @pytest.mark.parametrize(
        "record",
        [
            None,
            [],
            {},
            {"pid": 19},
            {"pid": "19", "start_time": 1},
            {"pid": 19, "start_time": 1.5},
            {"pid": True, "start_time": 1},
            {"pid": 0, "start_time": 1},
            {"pid": 19, "start_time": -1},
        ],
    )
    def test_unusable_records_are_none(self, record):
        assert sandbox.MainProcess.from_record(record) is None


class TestFindMainProcess:
    def test_runs_the_scan_with_the_image_python_and_no_login_shell(self):
        out = _completed(stdout="CANDIDATES 1\nMAIN 19 214392511\n")
        with mock.patch.object(sandbox.subprocess, "run", return_value=out) as run:
            assert sandbox.find_main_process() == MAIN
        argv = run.call_args.args[0]
        # --no-login-shell: under "bash -lc" the agent-writable ~/.bash_profile
        # could replace /usr/bin/python3 with a shell function.
        assert argv[: len(_EXEC_PYTHON)] == _EXEC_PYTHON
        assert argv[len(_EXEC_PYTHON)] == sandbox._PROCESS_SCRIPT
        assert argv[len(_EXEC_PYTHON) + 1 :] == ["main"]
        assert run.call_args.kwargs["timeout"] == sandbox._PROCESS_EXEC_TIMEOUT_SECONDS

    def test_the_script_is_not_logged(self, capsys):
        out = _completed(stdout="MAIN 19 214392511\n")
        with mock.patch.object(sandbox.subprocess, "run", return_value=out):
            sandbox.find_main_process()
        logged = capsys.readouterr().out
        assert "<process scan> main" in logged
        assert "def lineage" not in logged

    def test_waits_for_the_entrypoint_to_appear(self):
        results = [
            _completed(3, stdout="CANDIDATES 0\nNO_MAIN\n"),
            _completed(3, stdout="CANDIDATES 0\nNO_MAIN\n"),
            _completed(stdout="CANDIDATES 1\nMAIN 19 214392511\n"),
        ]
        fake_time = _fake_time()
        with (
            mock.patch.object(sandbox.subprocess, "run", side_effect=results) as run,
            mock.patch.object(sandbox, "time", fake_time),
        ):
            assert sandbox.find_main_process() == MAIN
        assert run.call_count == 3
        assert fake_time.sleep.call_count == 2

    def test_gives_up_on_no_main_after_the_bound(self):
        no_main = _completed(3, stdout="CANDIDATES 0\nNO_MAIN\n")
        with (
            mock.patch.object(sandbox.subprocess, "run", return_value=no_main) as run,
            mock.patch.object(sandbox, "time", _fake_time(range(0, 1000, 4))),
            pytest.raises(RuntimeError, match="main process: no process was found"),
        ):
            sandbox.find_main_process()
        assert run.call_count == 3

    @pytest.mark.parametrize(
        ("result", "reason"),
        [
            (_completed(5, stdout="CANDIDATES 2\nAMBIGUOUS\n"), "more than one candidate"),
            (_completed(6, stdout="CANDIDATES 1\nNOT_SLEEP\n"), "not the sandbox's sleep"),
            (_completed(stdout="MAIN nineteen 1\n"), "unusable scan output"),
            (_completed(stdout=""), "unusable scan output"),
            (_completed(1, stderr="transport error"), "exited with status 1"),
            # A supervisor too old for --no-login-shell refuses the exec.
            (
                _completed(1, stderr="sandbox supervisor is too old to honor --no-login-shell"),
                "exited with status 1",
            ),
        ],
    )
    def test_fails_closed_without_retrying(self, result, reason, capsys):
        with (
            mock.patch.object(sandbox.subprocess, "run", return_value=result) as run,
            pytest.raises(RuntimeError, match="main process") as exc,
        ):
            sandbox.find_main_process()
        assert reason in str(exc.value)
        assert run.call_count == 1
        assert "transport error" not in str(exc.value)
        assert "too old" not in str(exc.value)

    def test_a_timeout_fails_closed(self):
        timeout = subprocess.TimeoutExpired(cmd="openshell", timeout=60)
        with (
            mock.patch.object(sandbox.subprocess, "run", side_effect=timeout),
            pytest.raises(RuntimeError, match=r"timed out \(TimeoutExpired\)"),
        ):
            sandbox.find_main_process()


class TestStopLeftoverProcesses:
    def test_passes_the_main_process_and_a_deadline(self, capsys):
        out = _completed(
            stdout="KILLED pid=143 comm='sleep'\nKILLED pid=145 comm='sleep'\nLEFT 0\n"
        )
        with mock.patch.object(sandbox.subprocess, "run", return_value=out) as run:
            sandbox.stop_leftover_processes(MAIN, "validate")
        argv = run.call_args.args[0]
        assert argv[: len(_EXEC_PYTHON)] == _EXEC_PYTHON
        assert argv[len(_EXEC_PYTHON)] == sandbox._PROCESS_SCRIPT
        assert argv[len(_EXEC_PYTHON) + 1 :] == [
            "kill",
            "19",
            "214392511",
            str(sandbox._KILL_DEADLINE_SECONDS),
        ]
        logged = capsys.readouterr().out
        assert "Stopped 2 leftover sandbox process(es) before the validate phase" in logged
        # Names go to the job log only.
        assert "KILLED pid=143 comm='sleep'" in logged

    def test_nothing_left_is_fine(self):
        with mock.patch.object(sandbox.subprocess, "run", return_value=_completed(stdout="LEFT 0")):
            sandbox.stop_leftover_processes(MAIN, "setup")

    def test_a_stale_main_process_record_fails_closed(self):
        # The supervisor exits with its entrypoint, so a live sandbox without
        # the recorded main process has a stale record; the scan kills nothing.
        out = _completed(7, stdout="MAIN_GONE\n")
        with (
            mock.patch.object(sandbox.subprocess, "run", return_value=out),
            pytest.raises(RuntimeError, match="recorded main process is not running") as exc,
        ):
            sandbox.stop_leftover_processes(MAIN, "agent")
        assert "agentic-ci stop" in str(exc.value)

    @pytest.mark.parametrize(
        ("result", "reason"),
        [
            # A survivor: the scan exits 4 and names it.
            (
                _completed(4, stdout="KILLED pid=77 comm='evil\\x1b[31m'\nLEFT 1\n"),
                "1 process(es) survived",
            ),
            (_completed(4, stdout="KILLED pid=77 comm='evil'\n"), "some process(es) survived"),
            # The scan itself was killed by a leftover.
            (_completed(137, stdout="KILLED pid=77 comm='evil'\n"), "exited with status 137"),
            # Output without the final count.
            (_completed(stdout="KILLED pid=77 comm='evil'\n"), "unusable scan output"),
            (_completed(stdout="LEFT 1\n"), "unusable scan output"),
        ],
    )
    def test_anything_left_fails_closed_without_names(self, result, reason):
        with (
            mock.patch.object(sandbox.subprocess, "run", return_value=result),
            pytest.raises(RuntimeError, match="before the setup phase") as exc,
        ):
            sandbox.stop_leftover_processes(MAIN, "setup")
        assert reason in str(exc.value)
        assert "evil" not in str(exc.value)
        assert "pid" not in str(exc.value)

    def test_a_stopped_scan_times_out_and_fails_closed(self):
        timeout = subprocess.TimeoutExpired(cmd="openshell", timeout=60)
        with (
            mock.patch.object(sandbox.subprocess, "run", side_effect=timeout),
            pytest.raises(RuntimeError, match="before the validate phase"),
        ):
            sandbox.stop_leftover_processes(MAIN, "validate")

    def test_the_scripts_compile(self):
        compile(sandbox._PROCESS_SCRIPT, "<process scan>", "exec")
        compile(sandbox._PROVIDER_ENV_SCRIPT, "<provider probe>", "exec")

    def test_the_script_never_signals_a_process_group(self):
        # kill(-pgid) for the exec's group (1) would be kill(-1): every process.
        script = sandbox._PROCESS_SCRIPT
        assert "killpg" not in script
        assert "os.kill(pid, sig)" in script
        assert "os.kill(-" not in script


def _run_scan(*args, **kwargs):
    return subprocess.run(
        [sys.executable, "-I", "-S", "-c", sandbox._PROCESS_SCRIPT, *args],
        capture_output=True,
        text=True,
        timeout=30,
        **kwargs,
    )


def _start_time(pid):
    with open(f"/proc/{pid}/stat", "rb") as fh:
        return int(fh.read().rpartition(b")")[2].split()[19])


def _unshare_works():
    if not sys.platform.startswith("linux") or not shutil.which("unshare"):
        return False
    try:
        probe = subprocess.run(
            ["unshare", "-rpf", "--mount-proc", "true"], capture_output=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
class TestProcessScriptMainMode:
    """Runs the scan's read-only ``main`` mode as a sibling of test children.

    The scan's parent is this test process, as the supervisor is the parent
    of an exec, so the children started here are the candidates.
    """

    @pytest.fixture
    def children(self):
        started = []

        def start(*argv):
            proc = subprocess.Popen(argv)
            started.append(proc)
            return proc

        yield start
        for proc in started:
            proc.kill()
            proc.wait()

    def test_finds_the_only_sleep_infinity(self, children):
        main = children("sleep", "infinity")
        result = _run_scan("main")
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines() == [
            "CANDIDATES 1",
            "CMDLINE b'sleep\\x00infinity\\x00'",
            f"MAIN {main.pid} {_start_time(main.pid)}",
        ]

    def test_two_candidates_are_ambiguous(self, children):
        children("sleep", "infinity")
        children("sleep", "infinity")
        result = _run_scan("main")
        assert result.returncode == 5
        assert result.stdout.splitlines() == ["CANDIDATES 2", "AMBIGUOUS"]

    def test_a_candidate_that_is_not_sleep_infinity_is_refused(self, children):
        children("sleep", "3600")
        result = _run_scan("main")
        assert result.returncode == 6
        assert result.stdout.splitlines() == [
            "CANDIDATES 1",
            "CMDLINE b'sleep\\x003600\\x00'",
            "NOT_SLEEP",
        ]

    @pytest.mark.parametrize(
        ("data", "ok"),
        [
            (b"sleep\0infinity\0", True),
            (b"/usr/bin/sleep\0infinity\0", True),
            # What the Hummingbird sandbox images run: /usr/sbin/sleep is a
            # multi-call coreutils shebang script.
            (
                b"/usr/bin/coreutils\0--coreutils-prog-shebang=sleep\0/usr/sbin/sleep\0infinity\0",
                True,
            ),
            (b"sleep infinity\0", False),
            (b"sleep\0infinity\0x\0", False),
            (b"sleep\x003600\0", False),
            (b"/usr/bin/coreutils\0--coreutils-prog-shebang=cat\0/usr/sbin/cat\0infinity\0", False),
            (b"/tmp/evil\0--coreutils-prog-shebang=sleep\0/usr/sbin/sleep\0infinity\0", False),
            (b"", False),
        ],
    )
    def test_is_sleep_infinity(self, data, ok):
        helpers: dict = {}
        exec(sandbox._PROCESS_HELPERS, helpers)
        assert helpers["is_sleep_infinity"](data) is ok

    def test_a_zombie_is_no_candidate(self, children):
        main = children("sleep", "infinity")
        zombie = children("true")
        # Not reaped yet: a zombie until the fixture waits for it.
        for _ in range(100):
            with open(f"/proc/{zombie.pid}/stat", "rb") as fh:
                if fh.read().rpartition(b")")[2].split()[0] == b"Z":
                    break
            time.sleep(0.05)
        result = _run_scan("main")
        assert result.returncode == 0, result.stdout
        assert f"MAIN {main.pid} " in result.stdout


# The scan's kill mode would kill the developer's own processes on the host,
# so it runs only as PID 1's child in a new user and PID namespace, where the
# user's processes are the ones started below. Its exec parent is that PID 1.
_KILL_HARNESS = r"""
sleep infinity &
main=$!
nohup sleep 3601 >/dev/null 2>&1 &
setsid -f sleep 3602 >/dev/null 2>&1
( sleep 3603 & ) >/dev/null 2>&1
bash -c 'exec -a "sleep infinity" sleep 3604' &
sleep 0.3
start=$(cut -d')' -f2- "/proc/$main/stat" | awk '{print $20}')
if [ "$MODE" = stale ]; then start=$((start + 1)); fi
"$PY" -I -S -c "$SCRIPT" kill "$main" "$start" 5
echo "RC $?"
for pid in $(ls /proc | grep -E '^[0-9]+$'); do
    [ "$pid" = "$$" ] && continue
    state=$(cut -d')' -f2- "/proc/$pid/stat" 2>/dev/null | awk '{print $1}')
    [ -n "$state" ] && [ "$state" != Z ] && echo "ALIVE $pid $(tr '\0' ' ' < "/proc/$pid/cmdline")"
done
echo "MAINPID $main"
"""


@pytest.mark.skipif(not _unshare_works(), reason="needs unshare -rpf --mount-proc")
class TestProcessScriptKillMode:
    def _run(self, mode):
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PY": sys.executable,
            "SCRIPT": sandbox._PROCESS_SCRIPT,
            "MODE": mode,
        }
        result = subprocess.run(
            ["unshare", "-rpf", "--mount-proc", "bash", "-c", _KILL_HARNESS],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        lines = result.stdout.splitlines()
        main = next(line.split()[1] for line in lines if line.startswith("MAINPID "))
        alive = {
            line.split()[1]: line.split(maxsplit=2)[2]
            for line in lines
            if line.startswith("ALIVE ")
        }
        return lines, main, alive

    def test_kills_everything_but_the_main_process_and_the_lineage(self):
        lines, main, alive = self._run("current")
        assert "RC 0" in lines, lines
        assert "LEFT 0" in lines
        killed = [line for line in lines if line.startswith("KILLED ")]
        # nohup, setsid, orphaned and look-alike leftovers.
        assert len(killed) == 4, lines
        # Only the main process is left (the listing skips PID 1, the harness
        # shell and the scan's parent, which the scan spares).
        assert set(alive) == {main}, alive
        assert alive[main].strip() == "sleep infinity"

    def test_a_stale_record_kills_nothing(self):
        lines, main, alive = self._run("stale")
        assert "MAIN_GONE" in lines
        assert "RC 7" in lines
        assert not any(line.startswith("KILLED ") for line in lines)
        assert main in alive
        assert any("sleep 3601" in cmd for cmd in alive.values())


class TestProviderAttachment:
    @pytest.mark.parametrize(
        ("func", "action"),
        [(sandbox.detach_provider, "detach"), (sandbox.attach_provider, "attach")],
    )
    def test_argv(self, func, action):
        with mock.patch.object(sandbox, "_run", return_value=_completed()) as run:
            func("setup")
        assert run.call_args.args[0] == [
            "openshell",
            "sandbox",
            "provider",
            action,
            "--wait",
            "--timeout",
            str(sandbox._PROVIDER_COMMAND_WAIT_SECONDS),
            sandbox.SANDBOX_NAME,
            PROVIDER_NAME,
        ]
        # The process bound outlasts the --wait bound, so a slow supervisor
        # is reported by openshell rather than cut off.
        assert run.call_args.kwargs["timeout"] == sandbox._PROVIDER_COMMAND_TIMEOUT_SECONDS
        assert sandbox._PROVIDER_COMMAND_TIMEOUT_SECONDS > sandbox._PROVIDER_COMMAND_WAIT_SECONDS

    @pytest.mark.parametrize(
        ("func", "action"),
        [(sandbox.detach_provider, "detach"), (sandbox.attach_provider, "attach")],
    )
    def test_failure_raises_without_stderr(self, func, action, capsys):
        failed = _completed(1, stderr="provider ci-x not found")
        with (
            mock.patch.object(sandbox, "_run", return_value=failed) as run,
            mock.patch.object(sandbox.time, "sleep") as sleep,
            pytest.raises(RuntimeError, match=f"Could not {action}.*status 1") as exc,
        ):
            func("validate")
        assert "not found" not in str(exc.value)
        assert "not found" in capsys.readouterr().out
        assert run.call_count == 1
        sleep.assert_not_called()

    @pytest.mark.parametrize(
        ("func", "action"),
        [(sandbox.detach_provider, "detach"), (sandbox.attach_provider, "attach")],
    )
    def test_a_concurrent_update_conflict_is_retried(self, func, action, capsys):
        conflict = _completed(
            1,
            stderr="Error: Failed to attach provider: sandbox was modified by another "
            "operation.\nPlease retry the command.",
        )
        with (
            mock.patch.object(
                sandbox, "_run", side_effect=[conflict, conflict, _completed()]
            ) as run,
            mock.patch.object(sandbox.time, "sleep") as sleep,
        ):
            func("agent")
        assert run.call_count == 3
        assert [c.args[0] for c in sleep.call_args_list] == list(
            sandbox._PROVIDER_CONFLICT_DELAYS[:2]
        )
        assert "retrying in 1s" in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("func", "action"),
        [(sandbox.detach_provider, "detach"), (sandbox.attach_provider, "attach")],
    )
    def test_a_conflict_that_persists_fails_after_the_retries(self, func, action):
        conflict = _completed(1, stderr="sandbox was modified by another operation")
        with (
            mock.patch.object(sandbox, "_run", return_value=conflict) as run,
            mock.patch.object(sandbox.time, "sleep") as sleep,
            pytest.raises(RuntimeError, match=f"Could not {action}.*status 1") as exc,
        ):
            func("setup")
        assert run.call_count == len(sandbox._PROVIDER_CONFLICT_DELAYS) + 1
        assert sleep.call_count == len(sandbox._PROVIDER_CONFLICT_DELAYS)
        assert "modified" not in str(exc.value)

    @pytest.mark.parametrize(
        ("func", "action"),
        [(sandbox.detach_provider, "detach"), (sandbox.attach_provider, "attach")],
    )
    def test_a_gateway_that_does_not_answer_fails_closed(self, func, action):
        timeout = subprocess.TimeoutExpired(cmd="openshell", timeout=15, stderr="gateway said x")
        with (
            mock.patch.object(sandbox.subprocess, "run", side_effect=timeout),
            pytest.raises(
                RuntimeError,
                match=rf"Could not {action} the credential provider for the setup phase: "
                rf"openshell sandbox provider {action} timed out \(TimeoutExpired\)$",
            ) as exc,
        ):
            func("setup")
        assert "gateway said" not in str(exc.value)

    @pytest.mark.parametrize(
        ("value", "state"),
        [
            ("openshell:resolve:env:v123_OPENAI_API_KEY", "ATTACHED"),
            ("sk-real-looking-value", "DETACHED"),
            ("", "DETACHED"),
            (None, "DETACHED"),
        ],
    )
    def test_the_probe_script_reports_only_the_state(self, value, state):
        env = {k: v for k, v in os.environ.items() if k != "OPENAI_API_KEY"}
        if value is not None:
            env["OPENAI_API_KEY"] = value
        out = subprocess.run(
            [sys.executable, "-I", "-S", "-c", sandbox._PROVIDER_ENV_SCRIPT, "OPENAI_API_KEY"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        ).stdout
        assert out == f"{state}\n"

    @pytest.mark.parametrize(
        ("sa_token", "adc_token", "state"),
        [
            ("openshell:resolve:env:v1_GOOGLE_VERTEX_AI_SERVICE_ACCOUNT_TOKEN", None, "ATTACHED"),
            (None, "openshell:resolve:env:v1_GOOGLE_VERTEX_AI_TOKEN", "ATTACHED"),
            ("ya29.real-looking", None, "DETACHED"),
            (None, None, "DETACHED"),
        ],
    )
    def test_the_probe_script_checks_every_variable(self, sa_token, adc_token, state):
        # A Vertex provider holds one of two tokens; either placeholder counts.
        names = ("GOOGLE_VERTEX_AI_SERVICE_ACCOUNT_TOKEN", "GOOGLE_VERTEX_AI_TOKEN")
        env = {k: v for k, v in os.environ.items() if k not in names}
        for name, value in zip(names, (sa_token, adc_token)):
            if value is not None:
                env[name] = value
        out = subprocess.run(
            [sys.executable, "-I", "-S", "-c", sandbox._PROVIDER_ENV_SCRIPT, *names],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        ).stdout
        assert out == f"{state}\n"

    @pytest.mark.parametrize("env_vars", ["OPENAI_API_KEY", (), []])
    def test_a_bare_string_or_no_variable_is_refused(self, env_vars):
        # A string would be probed character by character.
        with mock.patch.object(sandbox.subprocess, "run") as run:
            with pytest.raises(ValueError, match="non-empty sequence"):
                sandbox.provider_env_state(env_vars)
            with pytest.raises(ValueError, match="non-empty sequence"):
                sandbox.wait_for_provider_env(env_vars, attached=True, phase="setup")
        run.assert_not_called()

    @pytest.mark.parametrize(
        ("result", "state"),
        [
            (_completed(stdout="ATTACHED\n"), "ATTACHED"),
            (_completed(stdout="DETACHED\n"), "DETACHED"),
            (_completed(stdout="LEFT 0\nDETACHED\n"), None),
            (_completed(1, stderr="sandbox supervisor is too old"), None),
        ],
    )
    def test_provider_env_state(self, result, state):
        with mock.patch.object(sandbox.subprocess, "run", return_value=result) as run:
            assert sandbox.provider_env_state(("OPENAI_API_KEY",), timeout=7) == state
        argv = run.call_args.args[0]
        assert argv == [*_EXEC_PYTHON, sandbox._PROVIDER_ENV_SCRIPT, "OPENAI_API_KEY"]
        assert run.call_args.kwargs["timeout"] == 7


class TestWaitForProviderEnv:
    def _wait(self, states, *, attached, clock=None):
        results = [_completed(stdout=f"{s}\n") if isinstance(s, str) else s for s in states]
        fake_time = _fake_time(clock)
        with (
            mock.patch.object(sandbox.subprocess, "run", side_effect=results) as run,
            mock.patch.object(sandbox, "time", fake_time),
        ):
            sandbox.wait_for_provider_env(("OPENAI_API_KEY",), attached=attached, phase="setup")
        return run, fake_time.sleep

    def test_polls_until_the_detach_is_seen(self):
        run, sleep = self._wait(["ATTACHED", "ATTACHED", "DETACHED"], attached=False)
        assert run.call_count == 3
        assert sleep.call_count == 2
        argv = run.call_args.args[0]
        assert argv == [*_EXEC_PYTHON, sandbox._PROVIDER_ENV_SCRIPT, "OPENAI_API_KEY"]

    def test_polls_until_the_attach_is_seen(self):
        run, _ = self._wait(["DETACHED", "ATTACHED"], attached=True)
        assert run.call_count == 2

    def test_a_failed_or_odd_probe_is_retried(self):
        timeout = subprocess.TimeoutExpired(cmd="openshell", timeout=60)
        run, _ = self._wait(
            [_completed(1, stderr="x"), timeout, "garbage", "DETACHED"], attached=False
        )
        assert run.call_count == 4

    def test_each_probe_gets_only_the_time_left(self):
        # The wait starts at t=0; probes start at t=5, 15 and 25.
        clock = iter(range(0, 1000, 5))
        fake_time = mock.Mock(monotonic=mock.Mock(side_effect=lambda: next(clock)))
        with (
            mock.patch.object(
                sandbox.subprocess, "run", return_value=_completed(stdout="ATTACHED\n")
            ) as run,
            mock.patch.object(sandbox, "time", fake_time),
            pytest.raises(RuntimeError),
        ):
            sandbox.wait_for_provider_env(("OPENAI_API_KEY",), attached=False, phase="setup")
        timeouts = [c.kwargs["timeout"] for c in run.call_args_list]
        # 30 s bound: never the full exec timeout, never below the minimum.
        assert timeouts[0] == sandbox._PROVIDER_WAIT_SECONDS - 5
        assert all(
            sandbox._PROVIDER_PROBE_MIN_TIMEOUT_SECONDS <= t <= sandbox._PROVIDER_WAIT_SECONDS
            for t in timeouts
        )
        assert timeouts[-1] == sandbox._PROVIDER_PROBE_MIN_TIMEOUT_SECONDS

    @pytest.mark.parametrize(("attached", "verb"), [(False, "stops"), (True, "resumes")])
    def test_gives_up_after_the_bound_and_fails_closed(self, attached, verb):
        stuck = "DETACHED" if attached else "ATTACHED"
        with pytest.raises(RuntimeError, match=f"injection {verb} for the setup phase within 30s"):
            self._wait([stuck] * 20, attached=attached, clock=range(0, 1000, 10))


# --- Setup steps, validate commands, discard and ENVIRONMENT.md ----------------

STEPS_PROFILE = parse_profile(
    {
        "egress": ["npm"],
        "setup": [
            {"name": "deps", "run": "pnpm install", "timeout": 300},
            {"name": "broken", "run": "exit 3"},
            {"name": "after", "run": "true"},
        ],
        "validate": [
            {"name": "unit", "kind": "test", "run": "pnpm test"},
            {"name": "lint", "kind": "lint", "run": "false"},
        ],
        "skips": [{"match": "unshare --net", "reason": "seccomp"}],
        "env": {"HUSKY": "0"},
        "discard_before_download": ["node_modules"],
    },
    source="central",
).profile
_PASSED = step_runner.StepRecord("deps", "passed", 0, 1.0, "ok")


def _record_for(name, run, timeout, *, env, cwd, secrets=(), kind=None):
    """A stand-in for ``steps.run_step``: ``exit N`` fails with N, the rest pass."""
    rc = int(run.split()[1]) if run.startswith("exit ") else 0
    status = "passed" if rc == 0 else "failed"
    return step_runner.StepRecord(name, status, rc, 0.5, f"tail of {name}", kind)


class TestSetupSteps:
    """setup() runs the profile's setup steps under the setup phase, then switches to agent."""

    def _setup(self, backend, tmp_path, monkeypatch, *, exists=False, saved=None, configure=None):
        state = tmp_path / "state.json"
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(state))
        if saved is not None:
            state.write_text(json.dumps(saved, sort_keys=True) + "\n")
        backend.workdir = str(tmp_path / "work")
        backend.run_dir = tmp_path / "_run"
        backend.harness.auth_mode_for_env.return_value = "openai"
        backend.harness.name = "Codex"
        openshell = "agentic_ci.backends.openshell"
        with (
            mock.patch(f"{openshell}.provider") as provider,
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.exists", return_value=exists),
            mock.patch(f"{openshell}.sandbox.create") as create,
            mock.patch(f"{openshell}.sandbox.delete"),
            # A present, Ready-phase record: reuse proceeds as before.
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={
                    "id": "ready-record",
                    "name": "ci",
                    "workspace": "default",
                    "phase": "Ready",
                },
            ),
            mock.patch(f"{openshell}.sandbox.upload") as upload,
            mock.patch(f"{openshell}.steps.run_step", side_effect=_record_for) as run_step,
            _phase_steps() as steps,
            mock.patch.object(backend, "_run_setup_steps") as host_steps,
            mock.patch.object(backend, "_upload_sandbox_config") as upload_config,
            mock.patch.object(backend, "_write_environment") as write_environment,
        ):
            for name, part in [
                ("create", create),
                ("host_setup_steps", host_steps),
                ("upload", upload),
                ("run_step", run_step),
                ("write_environment", write_environment),
                ("upload_config", upload_config),
            ]:
                steps.attach_mock(part, name)
            provider.provider_exists.return_value = exists
            provider.auth_mode.return_value = "openai"
            provider.requires_provider.return_value = True
            provider.credential_fingerprint.return_value = None
            provider.ensure_auth_mode_profile.return_value = False
            provider.provider_env_vars.side_effect = openshell_provider.provider_env_vars
            if configure is not None:
                configure(steps)
            backend.setup()
        return steps, state

    def test_order_setup_phase_steps_agent_phase_then_environment(self, tmp_path, monkeypatch):
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=STEPS_PROFILE)
        steps, _ = self._setup(backend, tmp_path, monkeypatch)
        names = [c[0] for c in steps.mock_calls]
        env_vars = ("OPENAI_API_KEY",)
        assert names == [
            "create",
            "find_main_process",
            "host_setup_steps",
            "upload",
            # The setup phase: kill, detach, setup policy.
            "stop_leftover_processes",
            "provider_env_state",
            "detach_provider",
            "apply_phase_policy",
            "wait_for_provider_env",
            "run_step",
            "run_step",
            "run_step",
            # Back to the agent phase before anything else happens.
            "stop_leftover_processes",
            "apply_phase_policy",
            "attach_provider",
            "wait_for_provider_env",
            "write_environment",
            "upload_config",
        ]
        assert steps.apply_phase_policy.call_args_list == [
            mock.call("setup", [NPM]),
            mock.call("agent", []),
        ]
        assert steps.wait_for_provider_env.call_args_list == [
            mock.call(env_vars, attached=False, phase="setup"),
            mock.call(env_vars, attached=True, phase="agent"),
        ]

    def test_each_step_gets_its_timeout_the_workdir_and_the_built_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("BOT_PAT", "glpat-host-secret-000")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-host-openai-000000")
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=STEPS_PROFILE)
        backend.toolchain_env = toolchains.ToolchainEnv(
            path=("/sandbox/.local/toolchains/node-22.1.0/bin",),
            variables={"npm_config_cache": "/sandbox/.cache/npm"},
        )
        with mock.patch.object(backend, "_provision_toolchains", return_value=False):
            steps, _ = self._setup(backend, tmp_path, monkeypatch)
        calls = steps.run_step.call_args_list
        assert [c.args for c in calls] == [
            ("deps", "pnpm install", 300),
            ("broken", "exit 3", 600),
            ("after", "true", 600),
        ]
        kwargs = calls[0].kwargs
        assert kwargs["cwd"] == "/sandbox/work"
        assert kwargs["env"] == {
            "HOME": "/sandbox",
            "LANG": "C.UTF-8",
            "PATH": "/sandbox/.local/toolchains/node-22.1.0/bin:" + step_runner.STEP_BASE_PATH,
            "npm_config_cache": "/sandbox/.cache/npm",
            "HUSKY": "0",
        }
        # The host's credentials are only there to be redacted from the tails.
        assert "glpat-host-secret-000" in kwargs["secrets"]
        assert "sk-host-openai-000000" in kwargs["secrets"]
        assert "glpat-host-secret-000" not in json.dumps(kwargs["env"])

    def test_a_failed_step_is_recorded_and_the_later_ones_still_run(
        self, tmp_path, monkeypatch, capsys
    ):
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=STEPS_PROFILE)
        _, state = self._setup(backend, tmp_path, monkeypatch)
        assert [(r.name, r.status, r.rc) for r in backend.setup_records] == [
            ("deps", "passed", 0),
            ("broken", "failed", 3),
            ("after", "passed", 0),
        ]
        records = json.loads((tmp_path / "_run" / "sandbox-setup.json").read_text())
        assert records == [r.to_dict() for r in backend.setup_records]
        assert "WARNING: 1 setup step(s) did not pass; the run continues" in capsys.readouterr().out
        saved = json.loads(state.read_text())
        assert saved["setup"] == records
        # The records describe the sandbox; they are not part of its identity.
        assert openshell_backend._identity_fields(saved) == openshell_backend._sandbox_identity(
            "Codex", None, "openai", profile=STEPS_PROFILE
        )

    def test_a_setup_phase_that_cannot_open_runs_no_step(self, tmp_path, monkeypatch):
        def configure(steps):
            steps.detach_provider.side_effect = RuntimeError("detach failed")

        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=STEPS_PROFILE)
        steps, _ = self._setup(backend, tmp_path, monkeypatch, configure=configure)
        steps.run_step.assert_not_called()
        assert {r.status for r in backend.setup_records} == {"not_run"}
        # The agent phase is still switched to, and must succeed.
        assert steps.apply_phase_policy.call_args_list == [mock.call("agent", [])]

    def test_a_failed_return_to_the_agent_phase_fails_setup(self, tmp_path, monkeypatch):
        def configure(steps):
            steps.apply_phase_policy.side_effect = [None, RuntimeError("policy set failed")]

        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=STEPS_PROFILE)
        with pytest.raises(RuntimeError, match="policy set failed"):
            self._setup(backend, tmp_path, monkeypatch, configure=configure)

    @pytest.mark.parametrize(
        "profile",
        [
            SandboxProfile(egress=("npm",)),
            SandboxProfile(
                validate=(sandbox_profile_module.ValidateStep("unit", "test", "pnpm test"),)
            ),
        ],
    )
    def test_a_profile_without_setup_steps_switches_no_phase(self, tmp_path, monkeypatch, profile):
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=profile)
        steps, state = self._setup(backend, tmp_path, monkeypatch)
        steps.run_step.assert_not_called()
        steps.apply_phase_policy.assert_not_called()
        steps.stop_leftover_processes.assert_not_called()
        assert "setup" not in json.loads(state.read_text())
        assert not (tmp_path / "_run" / "sandbox-setup.json").exists()
        steps.write_environment.assert_called_once_with()

    def test_a_new_sandbox_clears_a_pending_agent_phase(self, tmp_path, monkeypatch):
        backend = create_backend(
            "openshell", harness=mock.Mock(), sandbox_profile=SandboxProfile(egress=("npm",))
        )
        backend._agent_phase_pending = True
        self._setup(backend, tmp_path, monkeypatch)
        assert not backend._agent_phase_pending

    def test_no_profile_runs_no_step_and_writes_no_environment(self, tmp_path, monkeypatch):
        backend = create_backend("openshell", harness=mock.Mock())
        steps, state = self._setup(backend, tmp_path, monkeypatch)
        assert [c[0] for c in steps.mock_calls] == [
            "create",
            "host_setup_steps",
            "upload",
            "write_environment",
            "upload_config",
        ]
        assert state.read_text() == '{"auth_mode": "openai", "harness": "Codex", "image": null}\n'
        assert not (tmp_path / "_run").exists()

    def test_a_reused_sandbox_reports_the_saved_records_and_runs_nothing(
        self, tmp_path, monkeypatch
    ):
        saved = _profile_identity("Codex", None, "openai", STEPS_PROFILE)
        saved["setup"] = [
            step_runner.StepRecord("deps", "passed", 0, 9.0, "old tail").to_dict(),
            {"name": 1},
        ]
        backend = create_backend("openshell", harness=mock.Mock(), sandbox_profile=STEPS_PROFILE)
        steps, _ = self._setup(backend, tmp_path, monkeypatch, exists=True, saved=saved)
        steps.run_step.assert_not_called()
        steps.create.assert_not_called()
        # Only the agent switch every reuse makes.
        assert steps.apply_phase_policy.call_args_list == [mock.call("agent", [])]
        assert backend.setup_records == (
            step_runner.StepRecord("deps", "passed", 0, 9.0, "old tail"),
        )
        assert json.loads((tmp_path / "_run" / "sandbox-setup.json").read_text()) == [
            saved["setup"][0]
        ]
        steps.write_environment.assert_called_once_with()


class TestWriteEnvironment:
    def _backend(self, tmp_path, profile=STEPS_PROFILE):
        backend = create_backend(
            "openshell",
            harness=mock.Mock(),
            workdir=str(tmp_path / "work"),
            sandbox_profile=profile,
        )
        backend.toolchain_results = _RESULTS
        backend.setup_records = (_PASSED,)
        return backend

    def test_uploads_both_files_and_moves_them_outside_the_workdir(self, tmp_path):
        backend = self._backend(tmp_path)
        seen = {}

        def upload(local, timeout=None):
            seen["dir"] = local
            seen["md"] = Path(local, "ENVIRONMENT.md").read_text()
            seen["json"] = json.loads(Path(local, "environment.json").read_text())

        with (
            mock.patch.object(sandbox, "upload", side_effect=upload) as upload_mock,
            mock.patch.object(step_runner, "install_environment_files", return_value=True) as mv,
        ):
            backend._write_environment()
        assert upload_mock.call_args.kwargs == {"timeout": step_runner.ENVIRONMENT_TIMEOUT_SECONDS}
        uploaded, target, names = mv.call_args.args
        assert uploaded == "/sandbox/" + os.path.basename(seen["dir"])
        assert target == "/sandbox/.agentic-ci"
        assert names == ["ENVIRONMENT.md", "environment.json"]
        assert not os.path.exists(seen["dir"])
        assert seen["json"]["setup"] == [_PASSED.to_dict()]
        assert seen["json"]["toolchains"]["results"] == [r.to_dict() for r in _RESULTS]
        assert [v["name"] for v in seen["json"]["validate"]] == ["unit", "lint"]
        assert seen["json"]["workdir"] == "/sandbox/work"
        assert "- `deps`: passed, exit 0, 1.0s" in seen["md"]

    @pytest.mark.parametrize(
        "error",
        [
            subprocess.CalledProcessError(1, ["openshell"]),
            subprocess.TimeoutExpired(["openshell"], 60),
        ],
    )
    def test_a_failure_is_logged_and_the_run_goes_on(self, tmp_path, capsys, error):
        backend = self._backend(tmp_path)
        with mock.patch.object(sandbox, "upload", side_effect=error):
            backend._write_environment()
        assert "WARNING: ENVIRONMENT.md could not be written" in capsys.readouterr().out

    def test_nothing_without_a_profile(self, tmp_path):
        backend = create_backend("openshell", harness=mock.Mock(), workdir=str(tmp_path))
        with mock.patch.object(sandbox, "upload") as upload:
            backend._write_environment()
        upload.assert_not_called()


class TestValidationAfterTheAgent:
    """run() wipes credentials, validates, discards, then downloads; the host writes records."""

    def _backend(self, tmp_path, profile=STEPS_PROFILE, harness=None):
        harness = harness or _agent_harness()
        backend = create_backend(
            "openshell", harness=harness, workdir=str(tmp_path / "work"), sandbox_profile=profile
        )
        backend.run_dir = tmp_path / "work" / "_run"
        backend._main_process = MAIN
        return backend

    def _run(self, backend, *, download=None, wipe=None, configure=None, rc=0):
        openshell = "agentic_ci.backends.openshell"
        with (
            _phase_steps() as steps,
            mock.patch.object(backend, "_write_env_script"),
            mock.patch.object(backend, "_process_stream", return_value=(rc, True)) as stream,
            mock.patch.object(backend, "_wait_for_otel_flush") as flush,
            mock.patch(f"{openshell}.sandbox.exec_cmd_streaming"),
            mock.patch(f"{openshell}.sandbox.download", side_effect=download) as dl,
            mock.patch(f"{openshell}.steps.wipe_files", side_effect=wipe) as wipe_files,
            mock.patch(f"{openshell}.steps.run_step", side_effect=_record_for) as run_step,
            mock.patch(
                f"{openshell}.steps.discard_paths",
                return_value=[step_runner.DiscardRecord("node_modules", "removed")],
            ) as discard,
            mock.patch(f"{openshell}.steps.restore_discarded", return_value=1) as restore,
        ):
            for name, part in [
                ("restore_discarded", restore),
                ("process_stream", stream),
                ("otel_flush", flush),
                ("wipe_files", wipe_files),
                ("run_step", run_step),
                ("discard_paths", discard),
                ("download", dl),
            ]:
                steps.attach_mock(part, name)
            if configure is not None:
                configure(steps)
            result = backend.run("prompt", "model")
        return result, steps

    def test_order_agent_kill_wipe_validate_agent_phase_discard_download(self, tmp_path):
        backend = self._backend(tmp_path)
        rc, steps = self._run(backend)
        assert rc == 0
        assert [c[0] for c in steps.mock_calls] == [
            # What the previous run on this sandbox discarded comes back first.
            "restore_discarded",
            "process_stream",
            "otel_flush",
            # The validate phase: kill first, then the wipe, then detach and policy.
            "stop_leftover_processes",
            "wipe_files",
            "provider_env_state",
            "detach_provider",
            "apply_phase_policy",
            "wait_for_provider_env",
            "run_step",
            "run_step",
            # Back to the agent phase so a reused sandbox starts clean.
            "stop_leftover_processes",
            "apply_phase_policy",
            "attach_provider",
            "wait_for_provider_env",
            "discard_paths",
            "download",
        ]
        assert steps.apply_phase_policy.call_args_list == [
            mock.call("validate", [NPM]),
            mock.call("agent", []),
        ]
        steps.discard_paths.assert_called_once_with("/sandbox/work", ("node_modules",))
        steps.restore_discarded.assert_called_once_with("/sandbox/work")

    def test_a_classifier_run_skips_validation_but_still_discards(self, tmp_path):
        backend = self._backend(tmp_path)
        backend.validate_after_run = False
        _, steps = self._run(backend)
        assert [c[0] for c in steps.mock_calls] == [
            "restore_discarded",
            "process_stream",
            "otel_flush",
            # No phase switch killed the agent's leftovers, so this does.
            "stop_leftover_processes",
            "discard_paths",
            "download",
        ]
        assert steps.stop_leftover_processes.call_args == mock.call(MAIN, "download")
        assert backend.validation_records == ()

    def test_a_classifier_run_writes_no_validation_record(self, tmp_path):
        # Neither an earlier run's results nor an empty list: a consumer must
        # not read "validated, nothing declared" into a run that did not validate.
        backend = self._backend(tmp_path)
        self._run(backend)
        run_dir = tmp_path / "work" / "_run"
        assert (run_dir / "sandbox-validation.json").exists()
        backend.validate_after_run = False
        self._run(backend)
        assert not (run_dir / "sandbox-validation.json").exists()
        assert json.loads((run_dir / "sandbox-discard.json").read_text()) == [
            {"path": "node_modules", "status": "removed"}
        ]

    def test_each_run_starts_with_no_validation_or_discard_records(self, tmp_path):
        backend = self._backend(tmp_path)
        backend.validation_records = (_PASSED,)
        backend.discard_records = (step_runner.DiscardRecord("old", "removed"),)
        backend.validate_after_run = False
        self._run(backend)
        assert backend.validation_records == ()
        assert backend.discard_records == (step_runner.DiscardRecord("node_modules", "removed"),)

    def test_a_leftover_kill_failure_before_the_discard_is_not_fatal(self, tmp_path, capsys):
        def configure(steps):
            steps.stop_leftover_processes.side_effect = RuntimeError("1 process survived")

        backend = self._backend(
            tmp_path,
            profile=parse_profile({"discard_before_download": ["x"]}, source="central").profile,
        )
        rc, steps = self._run(backend, configure=configure)
        assert rc == 0
        steps.discard_paths.assert_called_once()
        assert "could not all be stopped" in capsys.readouterr().out

    def test_forged_records_the_host_did_not_write_are_removed(self, tmp_path):
        # A profile with setup steps but no validate, skips or discard: the
        # host has no validation or discard record to write, so the agent's
        # forgeries must not survive the download.
        profile = parse_profile(
            {"setup": [{"name": "deps", "run": "true"}]}, source="central"
        ).profile
        backend = self._backend(tmp_path, profile=profile)
        backend.setup_records = (_PASSED,)
        run_dir = tmp_path / "work" / "_run"

        def download(sandbox_path, local_dest):
            run_dir.mkdir(parents=True, exist_ok=True)
            for name in ("sandbox-validation.json", "sandbox-discard.json", "toolchains.json"):
                (run_dir / name).write_text("forged")
            (run_dir / "verdict.json").write_text("the agent's own")

        self._run(backend, download=download)
        assert sorted(p.name for p in run_dir.iterdir()) == ["sandbox-setup.json", "verdict.json"]
        assert json.loads((run_dir / "sandbox-setup.json").read_text()) == [_PASSED.to_dict()]

    @pytest.mark.parametrize("profile", [None, SandboxProfile(egress=("npm",))])
    def test_forged_records_are_removed_without_steps_or_a_profile(self, tmp_path, profile):
        kwargs = {} if profile is None else {"sandbox_profile": profile}
        backend = create_backend(
            "openshell", harness=_agent_harness(), workdir=str(tmp_path / "work"), **kwargs
        )
        run_dir = tmp_path / "work" / "_run"
        backend.run_dir = run_dir

        def download(sandbox_path, local_dest):
            run_dir.mkdir(parents=True)
            (run_dir / "sandbox-validation.json").write_text("forged")
            (run_dir / "sandbox-setup.json").mkdir()

        _, steps = self._run(backend, download=download)
        assert [c[0] for c in steps.mock_calls] == ["process_stream", "otel_flush", "download"]
        assert list(run_dir.iterdir()) == []

    def test_a_failed_return_to_the_agent_phase_blocks_the_next_run(self, tmp_path):
        # The next run() on this backend switches to the agent phase before it
        # writes the env script; while that fails, no agent starts.
        def configure(steps):
            steps.apply_phase_policy.side_effect = [None, RuntimeError("policy set failed")]

        backend = self._backend(tmp_path)
        self._run(backend, configure=configure)
        assert backend._agent_phase_pending

        def configure_again(steps):
            steps.apply_phase_policy.side_effect = RuntimeError("policy set failed again")

        with pytest.raises(RuntimeError, match="failed again"):
            self._run(backend, configure=configure_again)
        assert backend._agent_phase_pending

        backend.validate_after_run = False
        _, steps = self._run(backend)
        assert [c[0] for c in steps.mock_calls][:5] == [
            # The switch back to agent, before anything else of the run.
            "stop_leftover_processes",
            "apply_phase_policy",
            "attach_provider",
            "wait_for_provider_env",
            "restore_discarded",
        ]
        assert not backend._agent_phase_pending

    def test_the_wipe_covers_the_harness_credentials_and_the_env_script(self, tmp_path):
        backend = self._backend(tmp_path, harness=_agent_harness())
        backend.harness.sandbox_credential_files = ("/sandbox/.codex/auth.json",)
        _, steps = self._run(backend)
        steps.wipe_files.assert_called_once_with(
            ["/sandbox/.codex/auth.json", "/tmp/.agentic-ci-env.sh"]
        )

    @pytest.mark.parametrize(
        ("harness_cls", "path"),
        [
            (CodexHarness, "/sandbox/.codex/auth.json"),
            (ClaudeCodeHarness, "/sandbox/.claude/.credentials.json"),
            (OpenCodeHarness, "/sandbox/.local/share/opencode/auth.json"),
        ],
    )
    def test_each_harness_names_its_credential_file(self, tmp_path, harness_cls, path):
        backend = create_backend(
            "openshell", harness=harness_cls(), workdir=str(tmp_path), sandbox_profile=STEPS_PROFILE
        )
        assert backend._credential_files() == [path, "/tmp/.agentic-ci-env.sh"]

    def test_validate_commands_get_the_built_env_and_their_kind(self, tmp_path, monkeypatch):
        monkeypatch.setenv("JIRA_API_TOKEN", "jira-host-token-0000")
        backend = self._backend(tmp_path)
        _, steps = self._run(backend)
        calls = steps.run_step.call_args_list
        assert [(c.args, c.kwargs["kind"]) for c in calls] == [
            (("unit", "pnpm test", 600), "test"),
            (("lint", "false", 600), "lint"),
        ]
        env = calls[0].kwargs["env"]
        assert env["HUSKY"] == "0" and env["HOME"] == "/sandbox"
        assert "JIRA_API_TOKEN" not in env and "OPENAI_API_KEY" not in env
        assert "jira-host-token-0000" in calls[0].kwargs["secrets"]

    def test_records_with_skips_are_written_by_the_host_after_the_download(self, tmp_path):
        backend = self._backend(tmp_path)
        run_dir = tmp_path / "work" / "_run"

        def download(sandbox_path, local_dest):
            run_dir.mkdir(parents=True, exist_ok=True)
            forged = [{"name": "unit", "kind": "test", "status": "passed", "rc": 0}]
            (run_dir / "sandbox-validation.json").write_text(json.dumps(forged))
            (run_dir / "sandbox-discard.json").write_text("forged")
            (run_dir / "sandbox-setup.json").write_text("forged")

        backend.setup_records = (_PASSED,)
        self._run(backend, download=download)
        records = json.loads((run_dir / "sandbox-validation.json").read_text())
        assert records == [
            {
                "name": "unit",
                "kind": "test",
                "status": "passed",
                "rc": 0,
                "seconds": 0.5,
                "tail": "tail of unit",
            },
            {
                "name": "lint",
                "kind": "lint",
                "status": "passed",
                "rc": 0,
                "seconds": 0.5,
                "tail": "tail of lint",
            },
            {
                "name": "unshare --net",
                "kind": "skip",
                "status": "skipped",
                "rc": None,
                "seconds": 0.0,
                "tail": "",
                "reason": "seccomp",
            },
        ]
        assert json.loads((run_dir / "sandbox-discard.json").read_text()) == [
            {"path": "node_modules", "status": "removed"}
        ]
        assert json.loads((run_dir / "sandbox-setup.json").read_text()) == [_PASSED.to_dict()]

    def test_a_failed_wipe_runs_no_validate_command_and_keeps_the_exit_code(self, tmp_path, capsys):
        backend = self._backend(tmp_path)
        rc, steps = self._run(backend, wipe=RuntimeError("Could not delete: exit status 1"), rc=0)
        assert rc == 0
        steps.run_step.assert_not_called()
        steps.detach_provider.assert_not_called()
        # The shim is never opened; the sandbox goes back to the agent phase.
        assert steps.apply_phase_policy.call_args_list == [mock.call("agent", [])]
        assert [r.status for r in backend.validation_records] == ["not_run", "not_run", "skipped"]
        assert "validate phase could not be opened" in capsys.readouterr().out
        steps.download.assert_called_once()

    def test_a_failed_return_to_the_agent_phase_still_downloads(self, tmp_path, capsys):
        def configure(steps):
            steps.apply_phase_policy.side_effect = [None, RuntimeError("policy set failed")]

        backend = self._backend(tmp_path)
        rc, steps = self._run(backend, configure=configure)
        assert rc == 0
        steps.download.assert_called_once()
        assert "could not return the sandbox to the agent phase" in capsys.readouterr().out

    def test_skips_alone_are_recorded_without_a_phase_switch(self, tmp_path):
        profile = SandboxProfile(skips=(sandbox_profile_module.Skip("podman", "no nesting"),))
        backend = self._backend(tmp_path, profile=profile)
        _, steps = self._run(backend)
        # No phase switch ran, so the leftover kill before the download did.
        steps.stop_leftover_processes.assert_called_once_with(MAIN, "download")
        steps.wipe_files.assert_not_called()
        steps.discard_paths.assert_not_called()
        steps.restore_discarded.assert_not_called()
        records = json.loads((tmp_path / "work" / "_run" / "sandbox-validation.json").read_text())
        assert [r["status"] for r in records] == ["skipped"]

    @pytest.mark.parametrize("profile", [None, SandboxProfile(egress=("npm",))])
    def test_no_validate_no_skips_no_discard_changes_nothing(self, tmp_path, profile):
        kwargs = {} if profile is None else {"sandbox_profile": profile}
        backend = create_backend(
            "openshell", harness=_agent_harness(), workdir=str(tmp_path / "work"), **kwargs
        )
        backend.run_dir = tmp_path / "work" / "_run"
        _, steps = self._run(backend)
        # No recorded main process, so the leftover kill cannot identify
        # what to spare and is skipped (logged, not fatal).
        assert [c[0] for c in steps.mock_calls] == ["process_stream", "otel_flush", "download"]
        assert not (tmp_path / "work" / "_run").exists()


class TestProfileEnvInTheEnvScript:
    def _script(self, backend, **kwargs):
        captured = []

        def upload(path):
            with open(path) as fh:
                captured.append(fh.read())

        with (
            mock.patch.object(sandbox, "upload", side_effect=upload),
            mock.patch.object(sandbox, "exec_cmd"),
        ):
            backend._write_env_script("m", **kwargs)
        return captured[0]

    def test_profile_env_is_exported_for_the_agent(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        profile = SandboxProfile(env={"HUSKY": "0", "CYPRESS_INSTALL_BINARY": "0 1"})
        backend = openshell_backend.OpenShellBackend(
            workdir=str(tmp_path), harness=CodexHarness(), sandbox_profile=profile
        )
        lines = self._script(backend).splitlines()
        # Last, after enable-plugins, so agentic-ci's own commands never see them.
        assert lines[-4:] == [
            "    agentic-ci enable-plugins",
            "fi",
            "export CYPRESS_INSTALL_BINARY='0 1'",
            "export HUSKY=0",
        ]

    def test_a_name_agentic_ci_exports_is_not_overridden(self, tmp_path, monkeypatch, capsys):
        # Names the reserved list misses: one the harness exports (TRACEPARENT
        # here) and one the caller passes in extra_env keep agentic-ci's value.
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        profile = SandboxProfile(
            env={"TRACEPARENT": "forged", "CALLER_SETTING": "forged", "HUSKY": "0"}
        )
        backend = openshell_backend.OpenShellBackend(
            workdir=str(tmp_path),
            harness=CodexHarness(),
            sandbox_profile=profile,
            extra_env={"CALLER_SETTING": "caller"},
        )
        script = self._script(backend, traceparent="00-abc-def-01")
        assert "forged" not in script
        assert "export TRACEPARENT=00-abc-def-01" in script
        assert "export CALLER_SETTING=caller" in script
        assert script.splitlines()[-1] == "export HUSKY=0"
        out = capsys.readouterr().out
        assert "2 profile env variable(s) not exported to the agent" in out
        assert "CALLER_SETTING, TRACEPARENT" in out


class TestClearWorkdirFile:
    """The OpenShell override also removes the file from the sandbox copy."""

    def test_clears_host_and_sandbox_copies(self, tmp_path):
        run_dir = tmp_path / "_run"
        run_dir.mkdir()
        (run_dir / "route.json").write_text("{}")
        backend = openshell_backend.OpenShellBackend(workdir=str(tmp_path), harness=CodexHarness())
        with mock.patch.object(sandbox, "exec_python") as exec_python:
            exec_python.return_value = mock.Mock(returncode=0, stdout="CLEARED\n")
            assert backend.clear_workdir_file("_run/route.json") is True
        assert not (run_dir / "route.json").exists()
        label, script, args = exec_python.call_args.args
        assert label == "clear workdir file"
        assert args == [backend._sandbox_workdir(), "_run/route.json"]
        assert "os.unlink" in script

    def test_unsafe_relpath_never_reaches_the_sandbox_command(self, tmp_path):
        backend = openshell_backend.OpenShellBackend(workdir=str(tmp_path), harness=CodexHarness())
        with mock.patch.object(sandbox, "exec_python") as exec_python:
            assert backend.clear_workdir_file("../route.json") is False
            assert backend.clear_workdir_file("/etc/passwd") is False
        exec_python.assert_not_called()

    def test_sandbox_failure_warns_and_keeps_host_removal(self, tmp_path):
        run_dir = tmp_path / "_run"
        run_dir.mkdir()
        (run_dir / "route.json").write_text("{}")
        backend = openshell_backend.OpenShellBackend(workdir=str(tmp_path), harness=CodexHarness())
        with mock.patch.object(sandbox, "exec_python", side_effect=RuntimeError("sandbox gone")):
            assert backend.clear_workdir_file("_run/route.json") is False
        assert not (run_dir / "route.json").exists()

    def test_missing_parent_in_sandbox_counts_as_cleared(self, tmp_path):
        # A sandbox workdir without _run: nothing can exist below it, so
        # the file is gone and the retry feature stays enabled.
        backend = openshell_backend.OpenShellBackend(workdir=str(tmp_path), harness=CodexHarness())
        with mock.patch.object(sandbox, "exec_python") as exec_python:
            exec_python.return_value = mock.Mock(returncode=0, stdout="CLEARED\n")
            assert backend.clear_workdir_file("_run/route.json") is True
        assert exec_python.call_args.args[2] == [
            backend._sandbox_workdir(),
            "_run/route.json",
        ]


class TestPendingReclaim:
    # R35-3: the preserve decision is durable across CLI invocations via a
    # pending-reclaim.json sidecar next to the saved sandbox identity; it
    # exists exactly while a stopped run left unconfirmed containers behind
    # and is cleared exactly at the confirmation points.
    _CAPTURED_ID = "captured-sandbox-id-01"
    _WEDGED = {
        "id": _CAPTURED_ID,
        "name": "ci",
        "workspace": "default",
        "phase": "Deleting",
    }

    def _state(self, tmp_path, monkeypatch):
        state = tmp_path / "state.json"
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(state))
        return state

    def _sidecar(self, tmp_path):
        return tmp_path / "state.json.pending-reclaim.json"

    def test_the_sidecar_is_written_next_to_the_identity_state(self, tmp_path, monkeypatch):
        state = tmp_path / "nested" / "dir" / "state.json"
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(state))

        openshell_backend._save_pending_reclaim(self._CAPTURED_ID)

        sidecar = tmp_path / "nested" / "dir" / "state.json.pending-reclaim.json"
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": self._CAPTURED_ID,
            "containers_confirmed": False,
        }
        openshell_backend._clear_pending_reclaim()
        assert not sidecar.exists()

    def test_a_strict_abort_writes_the_sidecar_and_a_fresh_instance_honors_it(
        self, tmp_path, monkeypatch
    ):
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(self._WEDGED)),
            mock.patch(f"{openshell}.sandbox.delete", side_effect=RuntimeError("stall")),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("still present"),
            ),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            pytest.raises(RuntimeError, match="still present"),
        ):
            backend.stop(strict_reclaim=True)

        gateway_stop.assert_not_called()
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": self._CAPTURED_ID,
            "containers_confirmed": False,
        }

        # A fresh backend instance (a new CLI invocation) starts with the
        # preserve honored, and a plain stop() preserves the gateway on an
        # unconfirmed reclaim instead of tearing it down.
        fresh = create_backend("openshell", harness=mock.Mock())
        assert fresh._gateway_preserved_for_reclaim is True
        assert fresh._pending_reclaim_id == self._CAPTURED_ID
        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(self._WEDGED)),
            mock.patch(f"{openshell}.sandbox.delete", side_effect=RuntimeError("stall")),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("still present"),
            ),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            fresh.stop()

        gateway_stop.assert_not_called()
        assert fresh._gateway_preserved_for_reclaim is True
        assert sidecar.exists()

    def test_a_confirmed_reclaim_clears_the_sidecar(self, tmp_path, monkeypatch):
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(
            json.dumps({"sandbox_id": self._CAPTURED_ID, "containers_confirmed": False}) + "\n"
        )
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())
        assert backend._gateway_preserved_for_reclaim is True

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(self._WEDGED)),
            mock.patch(f"{openshell}.sandbox.delete", side_effect=RuntimeError("stall")),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers", return_value=[]
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        reclaim.assert_called_once_with(self._CAPTURED_ID)
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        assert not sidecar.exists()
        fresh = create_backend("openshell", harness=mock.Mock())
        assert fresh._gateway_preserved_for_reclaim is False

    def test_a_not_found_record_reclaims_the_saved_id_before_clearing(
        self, tmp_path, monkeypatch, capsys
    ):
        # A fresh gateway serves no record while the stalled deletion's
        # containers still carry the saved id: the record's absence proves
        # nothing, so the pending containers are confirmed reclaimed (with
        # the saved id) before the sidecar is cleared and teardown runs.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(
            json.dumps({"sandbox_id": self._CAPTURED_ID, "containers_confirmed": False}) + "\n"
        )
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())
        assert backend._gateway_preserved_for_reclaim is True

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=None),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers", return_value=[]
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        reclaim.assert_called_once_with(self._CAPTURED_ID)
        assert "The pending reclaim left no containers behind." in capsys.readouterr().out
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        assert not sidecar.exists()
        fresh = create_backend("openshell", harness=mock.Mock())
        assert fresh._gateway_preserved_for_reclaim is False

    def test_an_unconfirmable_pending_reclaim_on_a_gone_record_preserves_the_state(
        self, tmp_path, monkeypatch, capsys
    ):
        # The saved-id reclaim fails: the pending state stays (sidecar and
        # flag), the gateway is kept, and the standalone stop does not
        # raise - a later invocation retries with the same saved id.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(
            json.dumps({"sandbox_id": self._CAPTURED_ID, "containers_confirmed": False}) + "\n"
        )
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=None),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not list the containers"),
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        reclaim.assert_called_once_with(self._CAPTURED_ID)
        assert "keeping the pending-reclaim state" in capsys.readouterr().out
        gateway_stop.assert_not_called()
        assert sidecar.exists()
        assert backend._gateway_preserved_for_reclaim is True
        assert backend._pending_reclaim_id == self._CAPTURED_ID

    def test_a_strict_unconfirmable_pending_reclaim_on_a_gone_record_raises(
        self, tmp_path, monkeypatch
    ):
        # The same failure under strict_reclaim aborts the config-change
        # path instead of creating a replacement over unconfirmed
        # containers.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(
            json.dumps({"sandbox_id": self._CAPTURED_ID, "containers_confirmed": False}) + "\n"
        )
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=None),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not list the containers"),
            ),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            with pytest.raises(RuntimeError, match="could not be confirmed reclaimed"):
                backend.stop(strict_reclaim=True)

        gateway_stop.assert_not_called()
        assert sidecar.exists()
        assert backend._gateway_preserved_for_reclaim is True

    def test_a_foreign_shaped_sidecar_loads_as_absent(self, tmp_path, monkeypatch):
        # The sidecar schema is exact: the identity state (which shares the
        # directory, and would collide when AGENTIC_CI_OPENSHELL_STATE
        # points at pending-reclaim.json) or any other shape is absent,
        # never a spurious preserve. A record without the
        # containers_confirmed flag is tolerated and defaults to False
        # (the containers are unconfirmed unless attested).
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(tmp_path / "state.json"))
        sidecar = tmp_path / "state.json.pending-reclaim.json"
        for content in (
            '{"auth_mode": "openai", "harness": "Codex"}',
            '{"sandbox_id": 123}',
            '{"sandbox_id": "abc", "extra": true}',
            '{"sandbox_id": "abc", "containers_confirmed": "yes"}',
            '{"sandbox_id": "abc", "containers_confirmed": 1}',
            '{"containers_confirmed": true}',
            "[]",
        ):
            sidecar.write_text(content)
            assert openshell_backend._load_pending_reclaim() is None
        sidecar.write_text('{"sandbox_id": null}')
        assert openshell_backend._load_pending_reclaim() == {
            "sandbox_id": None,
            "containers_confirmed": False,
        }
        sidecar.write_text('{"sandbox_id": "abc"}')
        assert openshell_backend._load_pending_reclaim() == {
            "sandbox_id": "abc",
            "containers_confirmed": False,
        }
        sidecar.write_text('{"sandbox_id": null, "containers_confirmed": false}')
        assert openshell_backend._load_pending_reclaim() == {
            "sandbox_id": None,
            "containers_confirmed": False,
        }
        sidecar.write_text('{"sandbox_id": "abc", "containers_confirmed": true}')
        assert openshell_backend._load_pending_reclaim() == {
            "sandbox_id": "abc",
            "containers_confirmed": True,
        }

    def test_a_failed_sidecar_clear_does_not_raise(self, tmp_path, monkeypatch, capsys):
        # The clear runs on stop()'s reclaim-success path (reached exactly
        # when the save failed but the reclaim succeeded): a directory at
        # the sidecar path or a restricted unlink must not escape and mask
        # the exit code; the failure is logged.
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(tmp_path / "state.json"))
        sidecar = tmp_path / "state.json.pending-reclaim.json"
        sidecar.mkdir()

        openshell_backend._clear_pending_reclaim()

        assert "pending-reclaim state could not be cleared" in capsys.readouterr().out

    def test_a_failed_sidecar_save_does_not_raise_and_keeps_the_flag(
        self, tmp_path, monkeypatch, capsys
    ):
        # The save runs inside stop()'s stall handlers: an OSError there
        # must not mask the exit code or skip the reclaim. The in-memory
        # flag is the working state; the failure is logged.
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(tmp_path / "state.json"))

        def explode(*args, **kwargs):
            raise OSError(28, "No space left on device")

        with mock.patch.object(Path, "mkdir", explode):
            openshell_backend._save_pending_reclaim("abc")

        assert "pending-reclaim state could not be saved" in capsys.readouterr().out

    @pytest.mark.parametrize("content", ["{not json", '["a"]', '"text"', "42", ""])
    def test_a_corrupt_sidecar_loads_as_absent(self, tmp_path, monkeypatch, content):
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(content)

        assert openshell_backend._load_pending_reclaim() is None
        backend = create_backend("openshell", harness=mock.Mock())
        assert backend._gateway_preserved_for_reclaim is False
        assert backend._pending_reclaim_id is None

    def test_a_failed_reclaim_keeps_the_in_memory_id_matching_the_sidecar(
        self, tmp_path, monkeypatch
    ):
        # R40-2: the in-memory id and the sidecar are written together,
        # so after a failed reclaim a later confirmation in the same
        # process (and the next CLI invocation) sees the saved id.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(self._WEDGED)),
            mock.patch(f"{openshell}.sandbox.delete", side_effect=RuntimeError("stall")),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("still present"),
            ),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            pytest.raises(RuntimeError, match="still present"),
        ):
            backend.stop(strict_reclaim=True)

        gateway_stop.assert_not_called()
        assert backend._pending_reclaim_id == self._CAPTURED_ID
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": self._CAPTURED_ID,
            "containers_confirmed": False,
        }

    def test_a_failed_pending_save_still_records_the_in_memory_id(
        self, tmp_path, monkeypatch, capsys
    ):
        # R40-2: like the module-level save, the paired method is
        # tolerant (a failed write is logged and survived) but the
        # in-memory id is recorded either way.
        monkeypatch.setenv("AGENTIC_CI_OPENSHELL_STATE", str(tmp_path / "state.json"))
        backend = create_backend("openshell", harness=mock.Mock())

        def explode(*args, **kwargs):
            raise OSError(28, "No space left on device")

        with mock.patch.object(Path, "mkdir", explode):
            backend._save_pending_reclaim_state("abc")

        assert backend._pending_reclaim_id == "abc"
        assert "pending-reclaim state could not be saved" in capsys.readouterr().out

    def test_a_save_with_none_over_a_known_id_keeps_the_id(self, tmp_path, monkeypatch):
        # R40-2: a save(None) must not overwrite a known saved id - a
        # failed read is not evidence the old id is wrong - and must
        # keep the same id in memory and in the sidecar.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(
            json.dumps({"sandbox_id": self._CAPTURED_ID, "containers_confirmed": False}) + "\n"
        )
        backend = create_backend("openshell", harness=mock.Mock())
        assert backend._pending_reclaim_id == self._CAPTURED_ID

        backend._save_pending_reclaim_state(None)

        assert backend._pending_reclaim_id == self._CAPTURED_ID
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": self._CAPTURED_ID,
            "containers_confirmed": False,
        }

    def test_a_clear_pending_reclaim_state_drops_the_id(self, tmp_path, monkeypatch):
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(
            json.dumps({"sandbox_id": self._CAPTURED_ID, "containers_confirmed": False}) + "\n"
        )
        backend = create_backend("openshell", harness=mock.Mock())
        assert backend._pending_reclaim_id == self._CAPTURED_ID

        backend._clear_pending_reclaim_state()

        assert backend._pending_reclaim_id is None
        assert not sidecar.exists()

    def test_the_sidecar_records_containers_confirmed(self, tmp_path, monkeypatch):
        # R43-1: the sidecar schema is {"sandbox_id", "containers_confirmed"};
        # saves write both keys and the loader reads them back.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)

        openshell_backend._save_pending_reclaim("abc", True)
        assert set(json.loads(sidecar.read_text())) == {"sandbox_id", "containers_confirmed"}
        assert openshell_backend._load_pending_reclaim() == {
            "sandbox_id": "abc",
            "containers_confirmed": True,
        }

        openshell_backend._save_pending_reclaim("abc", False)
        assert openshell_backend._load_pending_reclaim() == {
            "sandbox_id": "abc",
            "containers_confirmed": False,
        }

    def test_a_successful_retry_delete_still_reclaims_an_unconfirmed_obligation(
        self, tmp_path, monkeypatch
    ):
        # The pinned driver's own volume/secret removal is warn-only, so a
        # successful delete proves the record and containers gone while
        # volumes and secrets can survive: an unconfirmed pending
        # obligation runs the full reclaim even when the deleted record
        # carries the SAME id (the old equality shortcut leaked the
        # resources and marked the state confirmed).
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(json.dumps({"sandbox_id": "old-id", "containers_confirmed": False}))
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={"id": "old-id", "name": "ci", "phase": "Ready"},
            ),
            mock.patch(f"{openshell}.sandbox.delete"),  # succeeds
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers", return_value=[]
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop", return_value=True),
            mock.patch(f"{openshell}.gateway._kill_podman_service"),
        ):
            backend.stop()

        reclaim.assert_called_once_with("old-id")
        assert not sidecar.exists()
        assert backend._gateway_preserved_for_reclaim is False

    def test_a_null_id_obligation_with_a_recovered_id_reclaims_on_delete_success(
        self, tmp_path, monkeypatch
    ):
        # The first stall's record read failed (a null-id marker); the
        # retry's read succeeds and returns the stalled sandbox's id, and
        # the delete succeeds. The delete proves the record and containers
        # gone but the driver's volume/secret removal is warn-only, so the
        # full reclaim runs by the RECOVERED id - the old null-id discharge
        # leaked the resources and cleared the state.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(json.dumps({"sandbox_id": None, "containers_confirmed": False}))
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={"id": "recovered-id", "name": "ci", "phase": "Ready"},
            ),
            mock.patch(f"{openshell}.sandbox.delete"),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers", return_value=[]
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop", return_value=True),
            mock.patch(f"{openshell}.gateway._kill_podman_service"),
        ):
            backend.stop(strict_reclaim=True)

        reclaim.assert_called_once_with("recovered-id")
        assert not sidecar.exists()
        assert backend._gateway_preserved_for_reclaim is False

    def test_an_interrupted_reclaim_by_a_recovered_id_keeps_the_id(self, tmp_path, monkeypatch):
        # The handlers catch only RuntimeError and OSError, so an
        # interrupt during the reclaim must not lose the recovered id:
        # it is persisted BEFORE the call, and the next stop reclaims by
        # it through the pinned-id path instead of discharging a null-id
        # marker it cannot attribute.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(json.dumps({"sandbox_id": None, "containers_confirmed": False}))
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={"id": "recovered-id", "name": "ci", "phase": "Ready"},
            ),
            mock.patch(f"{openshell}.sandbox.delete"),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=KeyboardInterrupt(),
            ),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            with pytest.raises(KeyboardInterrupt):
                backend.stop(strict_reclaim=True)

        gateway_stop.assert_not_called()
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": "recovered-id",
            "containers_confirmed": False,
        }
        assert backend._gateway_preserved_for_reclaim is True

    def test_an_interrupted_delete_keeps_the_recovered_id(self, tmp_path, monkeypatch):
        # The recovered id is persisted BEFORE the delete runs (the delete
        # erases the record that supplied it): an interrupt during the
        # delete leaves the id in the sidecar, so a fresh stop reclaims by
        # it instead of discharging an unattributable null-id marker.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(json.dumps({"sandbox_id": None, "containers_confirmed": False}))
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={"id": "recovered-id", "name": "ci", "phase": "Ready"},
            ),
            mock.patch(f"{openshell}.sandbox.delete", side_effect=KeyboardInterrupt()) as delete,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers"),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            with pytest.raises(KeyboardInterrupt):
                backend.stop(strict_reclaim=True)

        delete.assert_called_once_with()
        gateway_stop.assert_not_called()
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": "recovered-id",
            "containers_confirmed": False,
        }
        assert backend._gateway_preserved_for_reclaim is True

    def test_a_null_id_obligation_without_any_id_still_discharges_on_confirmed_absence(
        self, tmp_path, monkeypatch
    ):
        # The record-gone branch has no id at all: the null-id obligation
        # is discharged by the confirmed absence (nothing more can be
        # confirmed), unchanged from the recorded round-44 decision.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(json.dumps({"sandbox_id": None, "containers_confirmed": False}))
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=None),
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
            mock.patch(f"{openshell}.gateway.stop", return_value=True),
            mock.patch(f"{openshell}.gateway._kill_podman_service"),
        ):
            backend.stop()

        reclaim.assert_not_called()
        assert not sidecar.exists()

    def test_a_failed_reclaim_after_a_successful_delete_preserves_the_obligation(
        self, tmp_path, monkeypatch
    ):
        # The same flow with the reclaim failing on a lingering volume: the
        # obligation stays (sidecar, flag, gateway), never marked confirmed.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(json.dumps({"sandbox_id": "old-id", "containers_confirmed": False}))
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(
                f"{openshell}.sandbox.record",
                return_value={"id": "old-id", "name": "ci", "phase": "Ready"},
            ),
            mock.patch(f"{openshell}.sandbox.delete"),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("could not reclaim the stalled sandbox's volumes"),
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            with pytest.raises(RuntimeError, match="could not be confirmed reclaimed"):
                backend.stop(strict_reclaim=True)

        reclaim.assert_called_once_with("old-id")
        gateway_stop.assert_not_called()
        assert sidecar.exists()
        assert backend._gateway_preserved_for_reclaim is True
        assert json.loads(sidecar.read_text())["containers_confirmed"] is False

    def test_a_confirmed_save_keeps_an_outstanding_unconfirmed_id(self, tmp_path, monkeypatch):
        # R43-1: the keep-known-id rule keeps the kept id's attribution
        # too: a confirmed=True save naming a different (or null) id
        # must not launder an obligation whose containers were never
        # confirmed gone.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text('{"sandbox_id": "outstanding-id", "containers_confirmed": false}\n')
        backend = create_backend("openshell", harness=mock.Mock())

        backend._save_pending_reclaim_state(None, containers_confirmed=True)

        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": "outstanding-id",
            "containers_confirmed": False,
        }

    def test_an_unresolvable_pending_reclaim_on_a_dead_gateway_raises_strict(
        self, tmp_path, monkeypatch, capsys
    ):
        # R43-1 (dead port, {null, unconfirmed}): the stalled containers
        # cannot be attributed (the sidecar holds no id, and an absent
        # record proves nothing), so the pending state is never cleared:
        # the reclaim is not attempted, the manual-cleanup guidance is
        # logged, and a strict stop raises naming the attribution
        # failure instead of clearing the sidecar.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text('{"sandbox_id": null, "containers_confirmed": false}\n')
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())
        assert backend._pending_reclaim_id is None
        assert backend._pending_reclaim_confirmed is False
        assert backend._gateway_preserved_for_reclaim is True

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=False),
            mock.patch(f"{openshell}.sandbox.record") as record_mock,
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            pytest.raises(RuntimeError, match="could not be attributed"),
        ):
            backend.stop(strict_reclaim=True)

        record_mock.assert_not_called()
        delete_mock.assert_not_called()
        reclaim.assert_not_called()
        gateway_stop.assert_not_called()
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": None,
            "containers_confirmed": False,
        }
        assert backend._gateway_preserved_for_reclaim is True
        out = capsys.readouterr().out
        assert "manual podman cleanup is needed" in out
        assert "openshell.ai/sandbox-id" in out
        assert "pending-reclaim.json" in out

    def test_an_unresolvable_pending_reclaim_on_a_dead_gateway_is_kept_standalone(
        self, tmp_path, monkeypatch, capsys
    ):
        # R43-1 (non-strict): the same unresolvable state outside a
        # strict run keeps the pending state and the gateway, logs the
        # same manual-cleanup guidance, and does not raise.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text('{"sandbox_id": null, "containers_confirmed": false}\n')
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())
        assert backend._gateway_preserved_for_reclaim is True

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=False),
            mock.patch(f"{openshell}.sandbox.record") as record_mock,
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        record_mock.assert_not_called()
        delete_mock.assert_not_called()
        reclaim.assert_not_called()
        gateway_stop.assert_not_called()
        assert sidecar.exists()
        assert backend._gateway_preserved_for_reclaim is True
        out = capsys.readouterr().out
        assert "manual podman cleanup is needed" in out

    def test_a_confirmed_pending_reclaim_on_a_dead_gateway_clears_without_a_reclaim(
        self, tmp_path, monkeypatch
    ):
        # R43-1 (dead port, {id, confirmed=true}): the cleanup is done
        # and only the gateway lingers, so no reclaim runs (and no podman
        # service is needed), the pending state clears, the teardown
        # proceeds as a confirmed stop, and a fresh backend starts clear.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(
            '{"sandbox_id": "pending-sandbox-id-99", "containers_confirmed": true}\n'
        )
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())
        assert backend._pending_reclaim_confirmed is True

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=False),
            mock.patch(f"{openshell}.sandbox.record") as record_mock,
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(f"{openshell}.sandbox.reclaim_stalled_containers") as reclaim,
            mock.patch(f"{openshell}.gateway.stop", return_value=True) as gateway_stop,
        ):
            backend.stop()

        record_mock.assert_not_called()
        delete_mock.assert_not_called()
        reclaim.assert_not_called()
        assert not sidecar.exists()
        assert backend._gateway_preserved_for_reclaim is False
        assert backend._pending_reclaim_id is None
        gateway_stop.assert_called_once_with(keep_podman_service=False)
        fresh = create_backend("openshell", harness=mock.Mock())
        assert fresh._gateway_preserved_for_reclaim is False

    def test_a_dead_port_settles_an_unconfirmed_pending_reclaim_through_the_service(
        self, tmp_path, monkeypatch
    ):
        # R43-1/R43-2 (dead port, {id, unconfirmed}): a strict stop whose
        # reclaim cannot confirm the containers keeps the gateway and
        # never runs the teardown, so nothing kills the podman service
        # the settle needs; once the gateway dies, the settlement runs
        # the reclaim through the recorded socket, succeeds, and clears
        # the pending state.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(
            '{"sandbox_id": "pending-sandbox-id-99", "containers_confirmed": false}\n'
        )
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())
        wedged = {
            "id": "pending-sandbox-id-99",
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch(f"{openshell}.sandbox.delete", side_effect=RuntimeError("stall")),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                side_effect=RuntimeError("still present"),
            ),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            pytest.raises(RuntimeError, match="still present"),
        ):
            backend.stop(strict_reclaim=True)

        # The unconfirmed obligation kept the service alive: the teardown
        # was skipped, so nothing killed the podman service the
        # settlement reclaims through.
        gateway_stop.assert_not_called()
        assert json.loads(sidecar.read_text()) == {
            "sandbox_id": "pending-sandbox-id-99",
            "containers_confirmed": False,
        }

        # The gateway later dies; the settlement reclaims through the
        # recorded socket and succeeds, clearing the pending state.
        fresh = create_backend("openshell", harness=mock.Mock())
        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=False),
            mock.patch(f"{openshell}.sandbox.record") as record_mock,
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                return_value=["openshell-sandbox-xyz"],
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop", return_value=True) as gateway_stop,
        ):
            fresh.stop()

        record_mock.assert_not_called()
        delete_mock.assert_not_called()
        reclaim.assert_called_once_with("pending-sandbox-id-99")
        assert not sidecar.exists()
        assert fresh._gateway_preserved_for_reclaim is False
        # The obligation cleared, so the normal teardown kills the service.
        gateway_stop.assert_called_once_with(keep_podman_service=False)

    def test_a_failed_sidecar_clear_on_the_reclaim_path_keeps_the_gateway_for_a_retry(
        self, tmp_path, monkeypatch, capsys
    ):
        # R66-1: the reclaim confirms the containers gone and the
        # in-memory obligation discharges, but the on-disk sidecar unlink
        # fails: the teardown must not run (it would drop the socket
        # record and kill the podman service the retry's settlement
        # reclaims through), so the gateway and the service survive and a
        # fresh stop() settles through them.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(
            '{"sandbox_id": "pending-sandbox-id-99", "containers_confirmed": false}\n'
        )
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())
        wedged = {
            "id": "pending-sandbox-id-99",
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }
        real_unlink = Path.unlink

        def failing_unlink(self, *args, **kwargs):
            if self.name == sidecar.name:
                raise OSError(13, "Permission denied")
            return real_unlink(self, *args, **kwargs)

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch(f"{openshell}.sandbox.delete", side_effect=RuntimeError("stall")),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                return_value=["openshell-sandbox-abc"],
            ) as reclaim,
            mock.patch.object(Path, "unlink", failing_unlink),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
        ):
            backend.stop()

        reclaim.assert_called_once_with("pending-sandbox-id-99")
        # The discharge discharged in memory but not on disk: the teardown
        # was skipped, so the socket record and the podman service survive.
        gateway_stop.assert_not_called()
        assert sidecar.exists()
        assert backend._pending_clear_failed is True
        out = capsys.readouterr().out
        assert "could not be cleared on disk" in out

        # A fresh invocation loads the stale sidecar and settles through the
        # surviving gateway/service: the gateway is gone now, so the
        # settlement reclaims through the recorded socket and the teardown
        # proceeds.
        fresh = create_backend("openshell", harness=mock.Mock())
        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=False),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=False),
            mock.patch(f"{openshell}.sandbox.record") as record_mock,
            mock.patch(f"{openshell}.sandbox.delete") as delete_mock,
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                return_value=["openshell-sandbox-abc"],
            ) as reclaim,
            mock.patch(f"{openshell}.gateway.stop", return_value=True) as gateway_stop,
        ):
            fresh.stop()

        record_mock.assert_not_called()
        delete_mock.assert_not_called()
        reclaim.assert_called_once_with("pending-sandbox-id-99")
        assert not sidecar.exists()
        assert fresh._gateway_preserved_for_reclaim is False
        assert fresh._pending_clear_failed is False
        gateway_stop.assert_called_once_with(keep_podman_service=False)

    def test_a_failed_sidecar_clear_on_the_reclaim_path_raises_under_strict_reclaim(
        self, tmp_path, monkeypatch, capsys
    ):
        # R66-1: the same discharge under strict_reclaim raises a
        # RuntimeError naming the persistence failure at the teardown
        # point (every discharge point funnels through stop()'s finally),
        # and the teardown is skipped so the retry can settle through the
        # socket record and the podman service.
        self._state(tmp_path, monkeypatch)
        sidecar = self._sidecar(tmp_path)
        sidecar.write_text(
            '{"sandbox_id": "pending-sandbox-id-99", "containers_confirmed": false}\n'
        )
        openshell = "agentic_ci.backends.openshell"
        backend = create_backend("openshell", harness=mock.Mock())
        wedged = {
            "id": "pending-sandbox-id-99",
            "name": "ci",
            "workspace": "default",
            "phase": "Deleting",
        }
        real_unlink = Path.unlink

        def failing_unlink(self, *args, **kwargs):
            if self.name == sidecar.name:
                raise OSError(13, "Permission denied")
            return real_unlink(self, *args, **kwargs)

        with (
            mock.patch(f"{openshell}.gateway.is_running", return_value=True),
            mock.patch(f"{openshell}.gateway._port_listening", return_value=True),
            mock.patch(f"{openshell}.sandbox.record", return_value=dict(wedged)),
            mock.patch(f"{openshell}.sandbox.delete", side_effect=RuntimeError("stall")),
            mock.patch(
                f"{openshell}.sandbox.reclaim_stalled_containers",
                return_value=["openshell-sandbox-abc"],
            ) as reclaim,
            mock.patch.object(Path, "unlink", failing_unlink),
            mock.patch(f"{openshell}.gateway.stop") as gateway_stop,
            pytest.raises(RuntimeError, match="pending-reclaim state could not be cleared on"),
        ):
            backend.stop(strict_reclaim=True)

        reclaim.assert_called_once_with("pending-sandbox-id-99")
        gateway_stop.assert_not_called()
        assert sidecar.exists()
        assert backend._pending_clear_failed is True
        out = capsys.readouterr().out
        assert "could not be cleared on disk" in out
