"""Tests for OpenShell gateway lifecycle management."""

import errno
import os
import socket
import subprocess
import threading
from pathlib import Path
from unittest import mock

import pytest

from agentic_ci.backends.openshell import gateway


def test_start_uses_file_backed_sqlite(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    with (
        mock.patch.object(gateway, "check_version"),
        mock.patch.object(gateway, "_wait_for_socket"),
        mock.patch.object(gateway, "_socket_responsive", return_value=True),
        mock.patch.object(gateway, "_write_config"),
        mock.patch.object(gateway, "_generate_certs"),
        mock.patch.object(gateway, "_register"),
        mock.patch.object(gateway, "is_running", return_value=True),
        mock.patch.object(gateway.subprocess, "Popen") as popen,
    ):
        gateway.start()

    gateway_args = popen.call_args_list[1].args[0]
    database_url = gateway_args[gateway_args.index("--db-url") + 1]

    assert database_url.startswith("sqlite:")
    assert database_url.endswith(".db?mode=rwc")
    database_path = Path(database_url.removeprefix("sqlite:").removesuffix("?mode=rwc"))
    assert database_path.is_file()
    database_path.unlink()


def _start_with_mocks(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)
    with (
        mock.patch.object(gateway, "check_version"),
        mock.patch.object(gateway, "_wait_for_socket"),
        mock.patch.object(gateway, "_socket_responsive", return_value=True),
        mock.patch.object(gateway, "_write_config"),
        mock.patch.object(gateway, "_generate_certs"),
        mock.patch.object(gateway, "_register"),
        mock.patch.object(gateway, "is_running", return_value=True),
        mock.patch.object(gateway.subprocess, "Popen"),
    ):
        gateway.start()


def _recorded_socket(tmp_path):
    return (tmp_path / ".local" / "state" / "openshell" / "podman-socket").read_text().strip()


def _advancing_time():
    """A stand-in for the ``time`` module whose monotonic clock advances on sleep."""
    now = [0.0]
    return mock.Mock(
        monotonic=mock.Mock(side_effect=lambda: now[0]),
        sleep=mock.Mock(side_effect=lambda secs: now.__setitem__(0, now[0] + secs)),
    )


def test_start_records_the_driver_socket_preferring_openshell_podman_socket(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENSHELL_PODMAN_SOCKET", "/var/run/custom.sock")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))

    _start_with_mocks(monkeypatch, tmp_path)

    assert _recorded_socket(tmp_path) == "/var/run/custom.sock"


def test_start_records_the_driver_socket_defaulting_to_the_xdg_socket(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENSHELL_PODMAN_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))

    _start_with_mocks(monkeypatch, tmp_path)

    assert _recorded_socket(tmp_path) == f"{tmp_path / 'xdg'}/podman/podman.sock"


def test_record_driver_socket_falls_back_to_the_uid_path(monkeypatch, tmp_path):
    # start() makedirs(/run/user/<uid>/podman), which a host or CI runner may
    # not allow: assert on the resolution the record goes through instead of
    # launching start() for this branch.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENSHELL_PODMAN_SOCKET", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)

    gateway._record_driver_socket()

    assert _recorded_socket(tmp_path) == f"/run/user/{os.getuid()}/podman/podman.sock"


def test_driver_socket_returns_none_when_the_record_is_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))

    assert gateway.driver_socket() is None


def test_driver_socket_reads_the_recorded_socket(monkeypatch, tmp_path):
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")
    monkeypatch.setenv("HOME", str(tmp_path))

    assert gateway.driver_socket() == "/run/user/1234/podman/podman.sock"


def test_driver_socket_returns_none_for_an_invalid_utf8_record(monkeypatch, tmp_path):
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_bytes(b"\xff\n")
    monkeypatch.setenv("HOME", str(tmp_path))

    assert gateway.driver_socket() is None


def test_driver_socket_returns_none_for_an_empty_record(monkeypatch, tmp_path):
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("\n")
    monkeypatch.setenv("HOME", str(tmp_path))

    assert gateway.driver_socket() is None


def test_driver_socket_round_trips_surrounding_whitespace(monkeypatch, tmp_path):
    # The writer appends exactly one newline; only that newline is stripped on
    # read, so a socket path with surrounding whitespace survives verbatim.
    # Newlines inside the path and \r\n endings survive too: the read must not
    # translate line endings and must remove at most one trailing newline.
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    record.write_bytes(b"  /run/user/1234/my podman.sock \n")
    assert gateway.driver_socket() == "  /run/user/1234/my podman.sock "
    record.write_bytes(b"/run/user/1234/pod\nman.sock\n\n")
    assert gateway.driver_socket() == "/run/user/1234/pod\nman.sock\n"
    record.write_bytes(b"/run/user/1234/podman.sock\r\n")
    assert gateway.driver_socket() == "/run/user/1234/podman.sock\r"


def test_stop_removes_a_previous_invocations_database(monkeypatch, tmp_path):
    # The survivor branch keeps the database (a surviving gateway must keep
    # serving its record), and _GATEWAY_DB_PATH is process-local: the run
    # that later confirms the gateway down must still remove that database
    # via the recorded path, or every wedged-then-died gateway leaks its
    # SQLite file into ~/.local/state/openshell forever.
    monkeypatch.setenv("HOME", str(tmp_path))
    state_dir = tmp_path / ".local" / "state" / "openshell"
    state_dir.mkdir(parents=True)
    stale = state_dir / "gateway-stale.db"
    stale.write_text("stale")
    (state_dir / "gateway-db-path").write_text(f"{stale}\n")
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    with (
        mock.patch.object(gateway.subprocess, "run", return_value=mock.Mock(returncode=0)),
        mock.patch.object(gateway, "_kill_gateway", return_value=False),
        mock.patch.object(gateway, "_port_listening", return_value=False),
        mock.patch.object(gateway, "_remove_driver_socket_record"),
        mock.patch.object(gateway, "_kill_podman_service"),
    ):
        assert gateway.stop() is True

    assert not stale.exists()
    assert not (state_dir / "gateway-db-path").exists()


def test_stop_removes_gateway_database(monkeypatch, tmp_path):
    database_path = tmp_path / "gateway.db"
    database_files = [
        database_path,
        Path(f"{database_path}-journal"),
        Path(f"{database_path}-shm"),
        Path(f"{database_path}-wal"),
    ]
    for path in database_files:
        path.touch()
    # stop() removes the driver-socket record under $HOME; pin HOME so a
    # live record on a dev machine is never touched.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", str(database_path))

    with (
        mock.patch.object(gateway.subprocess, "run", return_value=mock.Mock(returncode=0)),
        mock.patch.object(gateway, "_kill_gateway"),
        mock.patch.object(gateway, "_port_listening", return_value=False),
        mock.patch.object(gateway, "_kill_podman_service"),
    ):
        gateway.stop()

    assert not any(path.exists() for path in database_files)
    assert gateway._GATEWAY_DB_PATH is None


def test_stop_removes_the_driver_socket_record(monkeypatch, tmp_path):
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    with (
        mock.patch.object(gateway.subprocess, "run", return_value=mock.Mock(returncode=0)),
        mock.patch.object(gateway, "_kill_gateway"),
        mock.patch.object(gateway, "_port_listening", return_value=False),
        mock.patch.object(gateway, "_kill_podman_service"),
    ):
        gateway.stop()

    assert not record.exists()


def test_remove_driver_socket_record_swallows_oserror(monkeypatch, tmp_path):
    # R12-4: any unlink error (EACCES, a directory at the path, anything
    # else) must not escape the record removal: it is best effort, and an
    # escaping exception would mask the run's exit code and skip the
    # podman-service teardown after it.
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")
    monkeypatch.setenv("HOME", str(tmp_path))

    with mock.patch.object(gateway.os, "remove", side_effect=PermissionError("denied")):
        gateway._remove_driver_socket_record()

    assert record.exists()


def test_stop_continues_when_removing_the_driver_socket_record_fails(monkeypatch, tmp_path):
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)
    kill_podman = mock.Mock()

    with (
        mock.patch.object(gateway.subprocess, "run", return_value=mock.Mock(returncode=0)),
        mock.patch.object(gateway, "_kill_gateway"),
        mock.patch.object(gateway, "_port_listening", return_value=False),
        mock.patch.object(gateway, "_kill_podman_service", kill_podman),
        mock.patch.object(gateway.os, "remove", side_effect=OSError("denied")),
    ):
        gateway.stop()

    kill_podman.assert_called_once_with()


def _read_gateway_config(home):
    return (Path(home) / ".config" / "openshell" / "gateway.toml").read_text()


def test_write_config_without_driver_images(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENSHELL_SUPERVISOR_IMAGE", raising=False)
    monkeypatch.delenv("OPENSHELL_SANDBOX_RUNTIME_IMAGE", raising=False)

    gateway._write_config()

    rendered = _read_gateway_config(tmp_path)
    assert "version = 2" in rendered
    assert 'bind_address = "0.0.0.0:17670"' in rendered
    assert 'compute_driver = "podman"' in rendered
    assert "compute_drivers" not in rendered
    assert "[openshell.drivers.podman]" not in rendered


def test_write_config_renders_supervisor_and_sandbox_runtime_images(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENSHELL_SUPERVISOR_IMAGE", "quay.io/x/supervisor:v1")
    monkeypatch.setenv("OPENSHELL_SANDBOX_RUNTIME_IMAGE", "quay.io/x/sandbox:v1")

    gateway._write_config()

    rendered = _read_gateway_config(tmp_path)
    assert rendered.endswith(
        "\n[openshell.drivers.podman]\n"
        'supervisor_image = "quay.io/x/supervisor:v1"\n'
        'sandbox_runtime_image = "quay.io/x/sandbox:v1"\n'
    )
    assert rendered.count("[openshell.drivers.podman]") == 1


@pytest.mark.parametrize("bad", ['"', "\\", "\n", "\r"])
@pytest.mark.parametrize(
    "env_name", ["OPENSHELL_SUPERVISOR_IMAGE", "OPENSHELL_SANDBOX_RUNTIME_IMAGE"]
)
def test_write_config_refuses_toml_special_characters(monkeypatch, tmp_path, env_name, bad):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENSHELL_SUPERVISOR_IMAGE", raising=False)
    monkeypatch.delenv("OPENSHELL_SANDBOX_RUNTIME_IMAGE", raising=False)
    monkeypatch.setenv(env_name, f"quay.io/x/image{bad}:v1")

    with pytest.raises(RuntimeError, match=f"^{env_name} contains characters not allowed"):
        gateway._write_config()

    assert not (tmp_path / ".config" / "openshell" / "gateway.toml").exists()


def test_write_config_renders_sandbox_runtime_image_alone(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENSHELL_SUPERVISOR_IMAGE", raising=False)
    monkeypatch.setenv("OPENSHELL_SANDBOX_RUNTIME_IMAGE", "quay.io/x/sandbox:v1")

    gateway._write_config()

    rendered = _read_gateway_config(tmp_path)
    assert "[openshell.drivers.podman]" in rendered
    assert 'sandbox_runtime_image = "quay.io/x/sandbox:v1"' in rendered
    assert "supervisor_image" not in rendered


def test_write_config_rewrites_when_images_change(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENSHELL_SUPERVISOR_IMAGE", "quay.io/x/supervisor:v1")
    monkeypatch.setenv("OPENSHELL_SANDBOX_RUNTIME_IMAGE", "quay.io/x/sandbox:v1")
    gateway._write_config()

    monkeypatch.setenv("OPENSHELL_SANDBOX_RUNTIME_IMAGE", "quay.io/x/sandbox:v2")
    gateway._write_config()

    rendered = _read_gateway_config(tmp_path)
    assert 'sandbox_runtime_image = "quay.io/x/sandbox:v2"' in rendered
    assert "sandbox:v1" not in rendered


def test_config_is_current_false_when_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENSHELL_SUPERVISOR_IMAGE", raising=False)
    monkeypatch.delenv("OPENSHELL_SANDBOX_RUNTIME_IMAGE", raising=False)

    assert not gateway.config_is_current()


def test_config_is_current_tracks_driver_image_changes(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENSHELL_SUPERVISOR_IMAGE", "quay.io/x/supervisor:v1")
    monkeypatch.setenv("OPENSHELL_SANDBOX_RUNTIME_IMAGE", "quay.io/x/sandbox:v1")
    gateway._write_config()
    assert gateway.config_is_current()

    monkeypatch.setenv("OPENSHELL_SANDBOX_RUNTIME_IMAGE", "quay.io/x/sandbox:v2")
    assert not gateway.config_is_current()


def test_config_is_current_false_when_unreadable(monkeypatch, tmp_path):
    # A directory where the file should be: stale, not a crash in setup().
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".config" / "openshell" / "gateway.toml").mkdir(parents=True)

    assert not gateway.config_is_current()


def _versions(cli, gw):
    outputs = {"openshell": cli, "openshell-gateway": gw}

    def fake_run(cmd, **kwargs):
        out = outputs[cmd[0]]
        if isinstance(out, Exception):
            raise out
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    return fake_run


@pytest.mark.parametrize(
    ("cli", "gw"),
    [
        ("openshell 0.1.2-rhaiv.0\n", "openshell-gateway 0.1.2-rhaiv.0\n"),
        ("openshell 0.1.3\n", "openshell-gateway 0.2.0\n"),
        ("openshell 1.0.0\n", "openshell-gateway 1.0.0\n"),
    ],
)
def test_check_version_accepts_supported_runtime(cli, gw):
    with mock.patch.object(gateway.subprocess, "run", side_effect=_versions(cli, gw)):
        gateway.check_version()


@pytest.mark.parametrize(
    ("cli", "gw", "message"),
    [
        (
            "openshell 0.0.116-rhaiv.11\n",
            "openshell-gateway 0.1.2\n",
            r"^OpenShell >= 0\.1\.2 required; openshell is 0\.0\.116$",
        ),
        (
            "openshell 0.1.2\n",
            "openshell-gateway 0.1.1\n",
            r"^OpenShell >= 0\.1\.2 required; openshell-gateway is 0\.1\.1$",
        ),
        (
            "openshell 0.1.2\n",
            FileNotFoundError("openshell-gateway"),
            r"^OpenShell >= 0\.1\.2 required; could not read the openshell-gateway version$",
        ),
        (
            "garbage <script>\n",
            "openshell-gateway 0.1.2\n",
            r"^OpenShell >= 0\.1\.2 required; could not read the openshell version$",
        ),
    ],
)
def test_check_version_rejects_old_or_unknown_runtime(cli, gw, message):
    with (
        mock.patch.object(gateway.subprocess, "run", side_effect=_versions(cli, gw)),
        pytest.raises(RuntimeError, match=message),
    ):
        gateway.check_version()


def test_start_checks_version_before_spawning_anything():
    with (
        mock.patch.object(gateway, "check_version", side_effect=RuntimeError("old")),
        mock.patch.object(gateway.subprocess, "Popen") as popen,
        pytest.raises(RuntimeError, match="old"),
    ):
        gateway.start()

    popen.assert_not_called()


def test_stop_tolerates_a_spawn_oserror_from_the_port_check(monkeypatch, tmp_path):
    # A spawn-level OSError from the port check is a read failure like
    # anywhere else: stop() must fall through to the podman service
    # teardown, never escape (it runs unguarded at the end of the run),
    # and confirm nothing about the gateway, so the record stays.
    monkeypatch.setenv("HOME", str(tmp_path))
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")

    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)
    with (
        mock.patch.object(gateway.subprocess, "run", return_value=mock.Mock(returncode=0)),
        mock.patch.object(gateway, "_kill_gateway", return_value=False),
        mock.patch.object(gateway, "_port_listening", side_effect=OSError(11)),
        mock.patch.object(gateway, "_kill_podman_service") as kill_service,
    ):
        gateway.stop()

    kill_service.assert_not_called()
    assert record.exists()


def test_stop_keeps_the_driver_socket_record_when_the_gateway_was_not_signaled(
    monkeypatch, tmp_path
):
    # R19-3: _kill_gateway() found no pid to signal (its ss lookup failed or
    # matched nothing) and the gateway's port is still open, so it may
    # still be running with the record its start() wrote. Removing the
    # record here would strand the still-running gateway's podman store
    # for the next reclaim, so the record survives until the gateway is
    # confirmed down.
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    def fake_run(cmd, **kwargs):
        if cmd[0] == "ss":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="LISTEN 0 511 127.0.0.1:9999\n", stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    fake_time = mock.Mock()
    with (
        mock.patch.object(gateway.subprocess, "run", side_effect=fake_run),
        mock.patch.object(gateway, "_port_listening", return_value=True),
        mock.patch.object(gateway, "time", fake_time),
        mock.patch.object(gateway, "_kill_podman_service"),
    ):
        gateway.stop()

    assert record.exists()


def test_stop_removes_the_driver_socket_record_when_the_kill_is_confirmed(monkeypatch, tmp_path):
    # R19-3: the kill found and signaled the gateway process, so the record
    # is dropped as in the normal shutdown path.
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    def fake_run(cmd, **kwargs):
        if cmd[0] == "ss":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='LISTEN 0 511 0.0.0.0:17670 users:(("openshell-gateway",pid=4321,fd=7))\n',
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        mock.patch.object(gateway.subprocess, "run", side_effect=fake_run),
        mock.patch.object(gateway.os, "kill") as kill,
        mock.patch.object(gateway, "_wait_for_pid"),
        mock.patch.object(gateway, "_port_listening", side_effect=[True, False]),
        mock.patch.object(gateway, "time", mock.Mock()),
        mock.patch.object(gateway, "_kill_podman_service"),
    ):
        gateway.stop()

    kill.assert_called_once_with(4321, gateway.signal.SIGTERM)
    assert not record.exists()


def test_stop_removes_the_driver_socket_record_when_the_gateway_is_down(monkeypatch, tmp_path):
    # R19-3: the kill found no pid, but the port is closed from the start
    # (the gateway already exited on its own), so the record is dropped at
    # the first check, without waiting the full budget.
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    def fake_run(cmd, **kwargs):
        if cmd[0] == "ss":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    fake_time = mock.Mock()
    with (
        mock.patch.object(gateway.subprocess, "run", side_effect=fake_run),
        mock.patch.object(gateway, "_port_listening", return_value=False) as port_check,
        mock.patch.object(gateway, "time", fake_time),
        mock.patch.object(gateway, "_kill_podman_service"),
    ):
        gateway.stop()

    assert not record.exists()
    port_check.assert_called_once_with(gateway.GATEWAY_PORT)
    fake_time.sleep.assert_not_called()


def _serve_once(sock_path, response: bytes):
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(sock_path)
    listener.listen(1)

    def serve():
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        with conn:
            conn.recv(4096)
            if response:
                conn.sendall(response)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return listener, thread


def test_socket_responsive_happy_path(tmp_path):
    sock_path = str(tmp_path / "podman.sock")
    listener, thread = _serve_once(
        sock_path,
        b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nLibpod-Api-Version: 4.0.0\r\n\r\n{}",
    )

    assert gateway._socket_responsive(sock_path, timeout=2.0) is True

    thread.join()
    listener.close()


def test_socket_responsive_connection_refused(tmp_path):
    # A socket file that nothing listens on: the connect is refused.
    sock_path = str(tmp_path / "podman.sock")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(sock_path)
    sock.close()

    assert gateway._socket_responsive(sock_path, timeout=1.0) is False


def test_socket_responsive_timeout(tmp_path):
    sock_path = str(tmp_path / "podman.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(sock_path)
    listener.listen(1)

    def serve():
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        # Accept the connection but never answer it.
        threading.Event().wait(5)
        conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    assert gateway._socket_responsive(sock_path, timeout=0.2) is False

    listener.close()


def test_socket_responsive_without_the_libpod_marker(tmp_path):
    sock_path = str(tmp_path / "podman.sock")
    listener, thread = _serve_once(
        sock_path, b"HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\n\r\nhello"
    )

    assert gateway._socket_responsive(sock_path, timeout=2.0) is False

    thread.join()
    listener.close()


def test_socket_responsive_empty_read(tmp_path):
    sock_path = str(tmp_path / "podman.sock")
    listener, thread = _serve_once(sock_path, b"")

    assert gateway._socket_responsive(sock_path, timeout=2.0) is False

    thread.join()
    listener.close()


def test_driver_socket_honors_a_custom_override_verbatim_without_probing(monkeypatch, tmp_path):
    # The pinned driver's serve mode honors OPENSHELL_PODMAN_SOCKET with no
    # responsiveness fallthrough, so the record must not probe it: probing
    # could record a different store than the driver uses (a wrong-store
    # success the reclaim must never report).
    custom = "/var/run/custom.sock"
    monkeypatch.setenv("OPENSHELL_PODMAN_SOCKET", custom)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))

    with mock.patch.object(gateway, "_socket_responsive") as probe:
        assert gateway._driver_socket() == custom

    probe.assert_not_called()


def test_driver_socket_returns_a_slow_custom_override_verbatim(monkeypatch, tmp_path):
    # A custom socket that answers pings slower than the probe would still
    # be used by the driver (no fallthrough), so it is recorded verbatim.
    monkeypatch.setenv("OPENSHELL_PODMAN_SOCKET", "/var/run/slow.sock")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))

    assert gateway._driver_socket() == "/var/run/slow.sock"


def test_driver_socket_probes_the_xdg_candidate_when_no_override_is_set(monkeypatch, tmp_path):
    xdg = tmp_path / "xdg"
    monkeypatch.delenv("OPENSHELL_PODMAN_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))

    def responsive(path, timeout=gateway._SOCKET_PROBE_TIMEOUT_SECONDS):
        assert timeout == gateway._SOCKET_PROBE_TIMEOUT_SECONDS
        return path == f"{xdg}/podman/podman.sock"

    with mock.patch.object(gateway, "_socket_responsive", side_effect=responsive):
        assert gateway._driver_socket() == f"{xdg}/podman/podman.sock"


def test_driver_socket_falls_through_to_the_uid_path(monkeypatch, tmp_path):
    uid_path = f"/run/user/{os.getuid()}/podman/podman.sock"
    monkeypatch.delenv("OPENSHELL_PODMAN_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))

    def responsive(path, timeout=gateway._SOCKET_PROBE_TIMEOUT_SECONDS):
        return path == uid_path

    with mock.patch.object(gateway, "_socket_responsive", side_effect=responsive):
        assert gateway._driver_socket() == uid_path


def test_driver_socket_returns_the_xdg_candidate_when_none_respond_and_no_override(
    monkeypatch, tmp_path
):
    xdg = tmp_path / "xdg"
    monkeypatch.delenv("OPENSHELL_PODMAN_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))

    def unresponsive(path, timeout=gateway._SOCKET_PROBE_TIMEOUT_SECONDS):
        return False

    with mock.patch.object(gateway, "_socket_responsive", side_effect=unresponsive):
        assert gateway._driver_socket() == f"{xdg}/podman/podman.sock"


def test_stop_removes_the_driver_socket_record_when_the_port_closes_after_the_kill(
    monkeypatch, tmp_path
):
    # The kill was signaled and the port closes on the first poll: the
    # record is dropped and the full budget is not waited out.
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    def fake_run(cmd, **kwargs):
        if cmd[0] == "ss":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='LISTEN 0 511 0.0.0.0:17670 users:(("openshell-gateway",pid=4321,fd=7))\n',
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    fake_time = mock.Mock()
    with (
        mock.patch.object(gateway.subprocess, "run", side_effect=fake_run),
        mock.patch.object(gateway.os, "kill"),
        mock.patch.object(gateway, "_wait_for_pid"),
        mock.patch.object(gateway, "_port_listening", side_effect=[True, False]),
        mock.patch.object(gateway, "time", fake_time),
        mock.patch.object(gateway, "_kill_podman_service"),
    ):
        gateway.stop()

    assert not record.exists()
    fake_time.sleep.assert_called_once_with(0.5)


def test_stop_restores_the_cli_registration_when_the_gateway_survives(monkeypatch, tmp_path):
    # The removal at the top of stop() clears the CLI registration; a
    # surviving process must get it back so the pending-reclaim retry's
    # sandbox CLI calls can reach the gateway (the record read and the
    # delete would otherwise dead-end while the port is held).
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    with (
        mock.patch.object(gateway.subprocess, "run", return_value=mock.Mock(returncode=0)),
        mock.patch.object(gateway, "_kill_gateway", return_value=False),
        mock.patch.object(gateway, "_port_listening", return_value=True),
        mock.patch.object(gateway, "time"),
        mock.patch.object(gateway, "_remove_driver_socket_record"),
        mock.patch.object(gateway, "_kill_podman_service"),
        mock.patch.object(gateway, "_register") as register,
    ):
        assert gateway.stop() is False

    register.assert_called_once_with()


def test_stop_survives_a_registration_restore_failure(monkeypatch, tmp_path):
    # A registration that cannot be restored is logged, never raised: the
    # retry's unconfirmed-read handling covers it.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    def broken_register():
        raise subprocess.CalledProcessError(1, ["openshell", "gateway", "add"])

    with (
        mock.patch.object(gateway.subprocess, "run", return_value=mock.Mock(returncode=0)),
        mock.patch.object(gateway, "_kill_gateway", return_value=False),
        mock.patch.object(gateway, "_port_listening", return_value=True),
        mock.patch.object(gateway, "time"),
        mock.patch.object(gateway, "_remove_driver_socket_record"),
        mock.patch.object(gateway, "_kill_podman_service"),
        mock.patch.object(gateway, "_register", side_effect=broken_register),
    ):
        assert gateway.stop() is False


def test_stop_keeps_the_driver_socket_record_when_the_port_stays_open(
    monkeypatch, tmp_path, capsys
):
    # The kill missed (ss unavailable, no pid matched) and the port stays
    # open through the whole budget: the record stays and the survival is
    # logged.
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    fake_time = mock.Mock()
    with (
        mock.patch.object(gateway.subprocess, "run", return_value=mock.Mock(returncode=0)),
        mock.patch.object(gateway, "_kill_gateway", return_value=False),
        mock.patch.object(gateway, "_port_listening", return_value=True) as port_check,
        mock.patch.object(gateway, "time", fake_time),
        mock.patch.object(gateway, "_kill_podman_service") as kill_service,
    ):
        gateway.stop()

    kill_service.assert_not_called()
    assert record.exists()
    assert port_check.call_count == 21
    assert fake_time.sleep.call_count == 20
    assert "survived the teardown" in capsys.readouterr().out


def test_port_listening_reads_econnrefused_as_the_only_conclusive_death():
    # A wedged gateway stops accepting, its backlog fills, and connect_ex
    # returns EAGAIN for a process that is alive: anything but ECONNREFUSED
    # must read as live, or the record would drop exactly when the reclaim
    # needs it.
    with mock.patch.object(gateway.socket.socket, "connect_ex", return_value=errno.EAGAIN):
        assert gateway._port_listening(gateway.GATEWAY_PORT) is True

    with mock.patch.object(gateway.socket.socket, "connect_ex", return_value=errno.ECONNREFUSED):
        assert gateway._port_listening(gateway.GATEWAY_PORT) is False

    with mock.patch.object(gateway.socket.socket, "connect_ex", return_value=0):
        assert gateway._port_listening(gateway.GATEWAY_PORT) is True


def test_port_listening_treats_a_socket_oserror_as_live():
    # The record must never fall to a guess: a check that cannot run reads
    # as live.
    with mock.patch.object(gateway.socket.socket, "connect_ex", side_effect=OSError(11)):
        assert gateway._port_listening(gateway.GATEWAY_PORT) is True


def test_port_listening_reports_a_real_loopback_listener(tmp_path):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        assert gateway._port_listening(port, timeout=1.0) is True
    finally:
        listener.close()


def test_port_listening_reports_a_closed_port():
    # Bind and close a port so nothing listens on it.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    assert gateway._port_listening(port, timeout=1.0) is False


def test_stop_returns_true_when_the_gateway_is_confirmed_stopped(monkeypatch, tmp_path):
    # R40-1: stop() reports whether the gateway is confirmed down (the
    # port closed, or it was never listening), so a recovery restart can
    # wait for a confirmed stop before starting a replacement.
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    with (
        mock.patch.object(gateway.subprocess, "run", return_value=mock.Mock(returncode=0)),
        mock.patch.object(gateway, "_kill_gateway"),
        mock.patch.object(gateway, "_port_listening", return_value=False),
        mock.patch.object(gateway, "_kill_podman_service"),
    ):
        assert gateway.stop() is True


def test_stop_returns_false_when_the_gateway_survived_the_teardown(monkeypatch, tmp_path):
    # R40-1: the kill missed (the port stays open through the whole
    # budget), so stop() reports False and keeps the podman-socket
    # record for the reclaim.
    record = tmp_path / ".local" / "state" / "openshell" / "podman-socket"
    record.parent.mkdir(parents=True)
    record.write_text("/run/user/1234/podman/podman.sock\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    with (
        mock.patch.object(gateway.subprocess, "run", return_value=mock.Mock(returncode=0)),
        mock.patch.object(gateway, "_kill_gateway", return_value=False),
        mock.patch.object(gateway, "_port_listening", return_value=True),
        mock.patch.object(gateway, "time", mock.Mock()),
        mock.patch.object(gateway, "_kill_podman_service"),
    ):
        assert gateway.stop() is False

    assert record.exists()


def test_start_waits_for_the_launched_socket_to_answer_before_recording(monkeypatch, tmp_path):
    # R40-3: the socket path appearing does not mean the launched
    # service answers yet. Recording in that window could pick another
    # candidate while the driver (probing later) picks the launched
    # one, so start() waits for the launched socket to respond before
    # _record_driver_socket runs.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENSHELL_PODMAN_SOCKET", raising=False)
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)
    launched = f"{xdg}/podman/podman.sock"
    probes = []

    def responsive(path, timeout=gateway._SOCKET_PROBE_TIMEOUT_SECONDS, deadline=None):
        probes.append(path)
        # Not answering at first, answering afterwards: both the wait
        # loop and the record's probe see the launched socket come up.
        return len(probes) > 1

    with (
        mock.patch.object(gateway, "check_version"),
        mock.patch.object(gateway, "_wait_for_socket"),
        mock.patch.object(gateway, "_socket_responsive", side_effect=responsive),
        mock.patch.object(gateway, "_write_config"),
        mock.patch.object(gateway, "_generate_certs"),
        mock.patch.object(gateway, "_register"),
        mock.patch.object(gateway, "is_running", return_value=True),
        mock.patch.object(gateway, "time", _advancing_time()),
        mock.patch.object(gateway.subprocess, "Popen"),
    ):
        gateway.start()

    assert probes[0] == launched
    # The wait loop probed at least twice, and the record's probe (after
    # the wait) saw the launched socket responsive: the record is the
    # launched socket, not the fallthrough candidate.
    assert _recorded_socket(tmp_path) == launched


def test_start_raises_and_stops_when_the_launched_socket_never_answers(monkeypatch, tmp_path):
    # R40-3: a launched podman service that never answers means the
    # gateway start is broken; start() fails instead of recording a
    # store the driver may not use, and its cleanup stop() runs.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENSHELL_PODMAN_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    with (
        mock.patch.object(gateway, "check_version"),
        mock.patch.object(gateway, "_wait_for_socket"),
        mock.patch.object(gateway, "_socket_responsive", return_value=False),
        mock.patch.object(gateway, "time", _advancing_time()),
        mock.patch.object(gateway, "_write_config"),
        mock.patch.object(gateway.subprocess, "Popen"),
        mock.patch.object(gateway, "stop") as stop,
        pytest.raises(RuntimeError, match="did not respond"),
    ):
        gateway.start()

    stop.assert_called_once_with()


def test_start_bounds_the_socket_wait_by_a_monotonic_deadline(monkeypatch, tmp_path):
    # R42-2: each probe may consume its full 1s timeout; the wait must end
    # at the 10s monotonic deadline, not after a fixed iteration count.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENSHELL_PODMAN_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    now = [0.0]
    probes = []

    def responsive(path, timeout=gateway._SOCKET_PROBE_TIMEOUT_SECONDS, deadline=None):
        probes.append(path)
        assert deadline is not None  # start() bounds each probe by the wait's deadline
        now[0] += 1.0  # the probe consumed its full 1s timeout
        return False

    def sleep(secs):
        now[0] += secs

    fake_time = mock.Mock(
        monotonic=mock.Mock(side_effect=lambda: now[0]),
        sleep=mock.Mock(side_effect=sleep),
    )

    with (
        mock.patch.object(gateway, "check_version"),
        mock.patch.object(gateway, "_wait_for_socket"),
        mock.patch.object(gateway, "_socket_responsive", side_effect=responsive),
        mock.patch.object(gateway, "time", fake_time),
        mock.patch.object(gateway, "_write_config"),
        mock.patch.object(gateway.subprocess, "Popen"),
        mock.patch.object(gateway, "stop") as stop,
        pytest.raises(RuntimeError, match="did not respond within 10s"),
    ):
        gateway.start()

    stop.assert_called_once_with()
    assert now[0] == pytest.approx(10.0)
    # Each probe costs 1s (plus 0.5s of sleep between probes); the loop
    # exits at the deadline, far short of 20 iterations.
    assert len(probes) < 20


def test_start_skips_the_socket_wait_when_the_override_is_set(monkeypatch, tmp_path):
    # R42-3: with OPENSHELL_PODMAN_SOCKET set, the record honors the
    # override verbatim and the driver validates the custom socket itself,
    # so the responsiveness wait guards a decision that cannot happen. A
    # stale leftover listener on the launched XDG socket must not abort a
    # working start.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENSHELL_PODMAN_SOCKET", "/var/run/custom.sock")
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    with (
        mock.patch.object(gateway, "check_version"),
        mock.patch.object(gateway, "_wait_for_socket") as wait_for_socket,
        mock.patch.object(gateway, "_socket_responsive") as responsive,
        mock.patch.object(gateway, "_write_config"),
        mock.patch.object(gateway, "_generate_certs"),
        mock.patch.object(gateway, "_register"),
        mock.patch.object(gateway, "is_running", return_value=True),
        mock.patch.object(gateway.subprocess, "Popen"),
    ):
        gateway.start()

    wait_for_socket.assert_called_once_with(f"{xdg}/podman/podman.sock")
    responsive.assert_not_called()
    assert _recorded_socket(tmp_path) == "/var/run/custom.sock"


def test_socket_responsive_bounds_each_operation_by_the_remaining_deadline(monkeypatch):
    # R43-3: a dribbling peer must not stretch one probe past the
    # caller's deadline - the per-op timeout alone accumulates over the
    # recv loop. Each operation re-reads the remaining budget (capped to
    # [0.01, 1.0] seconds) and the loop stops once the deadline passes.
    now = [0.0]
    monkeypatch.setattr(gateway.time, "monotonic", lambda: now[0])

    class FakeSocket:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, value):
            self.timeouts.append(value)

        def connect(self, path):
            now[0] += self.timeouts[-1]

        def sendall(self, data):
            now[0] += self.timeouts[-1]

        def recv(self, size):
            now[0] += self.timeouts[-1]
            return b"x"  # dribbles forever: never the marker, never empty

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake = FakeSocket()
    monkeypatch.setattr(gateway.socket, "socket", lambda *args, **kwargs: fake)

    deadline = 10.0
    assert gateway._socket_responsive("/fake/podman.sock", deadline=deadline) is False

    # Every operation was bounded by the remaining budget (never more than
    # 1 second), and the probe stopped at the deadline instead of
    # accumulating one more second per recv past it.
    assert all(0.01 <= t <= 1.0 for t in fake.timeouts)
    assert now[0] == pytest.approx(deadline)


def test_socket_responsive_with_an_expired_deadline_fails_fast(monkeypatch):
    # R43-3: a deadline already in the past yields the 10ms floor, and
    # the recv loop breaks immediately instead of spinning.
    now = [0.0]
    monkeypatch.setattr(gateway.time, "monotonic", lambda: now[0])

    class FakeSocket:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, value):
            self.timeouts.append(value)

        def connect(self, path):
            now[0] += self.timeouts[-1]

        def sendall(self, data):
            now[0] += self.timeouts[-1]

        def recv(self, size):
            now[0] += self.timeouts[-1]
            return b"x"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake = FakeSocket()
    monkeypatch.setattr(gateway.socket, "socket", lambda *args, **kwargs: fake)

    assert gateway._socket_responsive("/fake/podman.sock", deadline=-1.0) is False
    assert fake.timeouts[0] == pytest.approx(0.01)
    # connect and sendall each consumed the 10ms floor; recv never ran
    # because the loop breaks as soon as the (passed) deadline is seen.
    assert now[0] == pytest.approx(0.02)


def test_socket_responsive_without_a_deadline_keeps_a_single_fixed_timeout(monkeypatch):
    # R43-3: None (the _driver_socket candidate probing) keeps today's
    # behavior: one settimeout(timeout) for the whole probe, no per-op
    # re-bounding.
    now = [0.0]
    monkeypatch.setattr(gateway.time, "monotonic", lambda: now[0])

    class FakeSocket:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, value):
            self.timeouts.append(value)

        def connect(self, path):
            now[0] += self.timeouts[-1]

        def sendall(self, data):
            now[0] += self.timeouts[-1]

        def recv(self, size):
            now[0] += self.timeouts[-1]
            return b"HTTP/1.0 200 OK\r\nLibpod-Api-Version: 4.0.0\r\n\r\n"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake = FakeSocket()
    monkeypatch.setattr(gateway.socket, "socket", lambda *args, **kwargs: fake)

    assert gateway._socket_responsive("/fake/podman.sock", timeout=0.5) is True
    assert fake.timeouts == [0.5]


def test_stop_keeps_the_podman_service_when_asked(monkeypatch, tmp_path):
    # R43-2: a pending container cleanup still needs the service - the
    # settlement reclaims through the recorded socket - so the teardown
    # passes keep_podman_service=True while the obligation is
    # outstanding; the default kills the service. Everything else in the
    # teardown is unchanged.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_GATEWAY_DB_PATH", None)

    for keep, expected in ((True, 0), (False, 1)):
        with (
            mock.patch.object(gateway.subprocess, "run", return_value=mock.Mock(returncode=0)),
            mock.patch.object(gateway, "_kill_gateway"),
            mock.patch.object(gateway, "_port_listening", return_value=False),
            mock.patch.object(gateway, "_kill_podman_service") as kill_service,
        ):
            assert gateway.stop(keep_podman_service=keep) is True
        assert kill_service.call_count == expected
