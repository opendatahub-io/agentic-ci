"""Podman container backend for agentic-ci."""

from __future__ import annotations

import os
import subprocess
import tempfile
from typing import TYPE_CHECKING
from uuid import uuid4

from agentic_ci import log
from agentic_ci.backend import Backend
from agentic_ci.gcp import find_credentials as _find_gcp_credentials
from agentic_ci.harness import AGENT_EFFORT_ENV_VAR, SKILL_DIR_ENV_VAR
from agentic_ci.plugins import is_skill_name, parse_skill_dir

if TYPE_CHECKING:
    from agentic_ci.harness import Harness


_OPENAI_CREDENTIAL_ENV_VARS = frozenset({"OPENAI_API_KEY"})
_ANTHROPIC_CREDENTIAL_ENV_VARS = frozenset({"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"})

# Seconds ``agentic-ci skill-dir`` may take in the container. Longer than the
# lookup's own ``codex plugin list`` timeout (``plugins._CODEX_JSON_TIMEOUT``),
# so a hung codex is ended inside the container before the host gives up on
# the podman exec client and starts the agent.
_SKILL_DIR_TIMEOUT = 150


class PodmanBackend(Backend):
    """Runs an AI agent inside a persistent Podman container.

    setup() creates a long-running detached container. run() execs
    the agent inside it. stop() tears it down. The work directory is
    mounted into the container and gcloud credentials are mounted
    read-only. The host's git control files (``.git/config``, hooks,
    ``info/``) are recorded each time the container starts. After each run
    the container is stopped, which kills every process the agent left
    behind, and the host copy is restored and released; the next run records
    the host copy again (keeping host edits made between runs) and starts the
    container again.
    """

    def __init__(
        self,
        workdir=".",
        image=None,
        timeout=1200,
        extra_env=None,
        *,
        harness: Harness,
        allow_host_setup: bool = False,
    ):
        super().__init__(
            workdir=workdir, image=image, harness=harness, allow_host_setup=allow_host_setup
        )
        self.timeout = timeout
        self._container_name = f"agentic-ci-{uuid4().hex}"
        self._config_dir = None
        self._extra_env = extra_env or {}
        # True while the container is stopped between runs; see _park().
        self._parked = False

    def setup(self, otel_port=None):
        env = {**os.environ, **self._extra_env}
        auth_mode = self.harness.auth_mode_for_env(env)
        self.harness.validate_credentials(env)
        self._resolve_image()
        if auth_mode == "vertex":
            self._resolve_credentials()
        self._resolve_sandbox_config(otel_enabled=otel_port is not None)
        self._run_setup_steps()

        if self.is_running():
            # No snapshot here: an agent may already have written .git.
            log.section("Podman container already running")
            return

        subprocess.run(["podman", "rm", "-f", self._container_name], capture_output=True)

        if os.getuid() == 0:
            log.detail("Container user", "root (chown workdir)")
            subprocess.run(
                ["chown", "-R", "1000:1000", self.workdir],
                capture_output=True,
            )
        else:
            log.detail("Container user", "rootless (userns keep-id)")

        # The bind mount lets the agent write the host's .git; record the host
        # copy (with the ownership set above) before the container starts.
        # run() and stop() restore it.
        self._snapshot_host_git()

        env_args = self._build_env_args(env)
        vol_args = self._build_vol_args()

        user_args = (
            ["--user", "1000:1000"] if os.getuid() == 0 else ["--userns=keep-id:uid=1000,gid=1000"]
        )

        if self._is_local_image():
            log.section("Local image, skipping pull")
        else:
            log.section("Pulling image")
            proc = subprocess.Popen(
                ["podman", "pull", self.image],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            for line in proc.stdout:
                log.info(line.decode("utf-8", errors="replace").rstrip())
            rc = proc.wait()
            if rc != 0:
                raise subprocess.CalledProcessError(rc, ["podman", "pull", self.image])

        cmd = [
            "podman",
            "run",
            "-d",
            "--name",
            self._container_name,
            "--pull",
            "never",
            "--network",
            "host",
            *user_args,
            *env_args,
            *vol_args,
            "--workdir",
            "/workspace",
            self.image,
            "bash",
            "-c",
            f"sleep {self.timeout}",
        ]

        subprocess.run(cmd, check=True, capture_output=True, env=env)
        log.section("Podman container started")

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
        if self._parked:
            self._unpark()
        elif not self.is_running():
            self.setup(otel_port=otel_port)

        log.section(f"Executing {self.harness.name} in container")
        otel_env = self.harness.build_otel_exec_env(otel_port, traceparent=traceparent)
        effort_env = ["--env", f"{AGENT_EFFORT_ENV_VAR}={effort}"] if effort is not None else []
        skill_dir_env = self._skill_dir_env_args()
        otel_endpoint = f"http://127.0.0.1:{otel_port}" if otel_port else None
        agent_args = self.harness.build_args(
            prompt, model, extra_args, otel_endpoint=otel_endpoint, effort=effort
        )

        try:
            proc = subprocess.Popen(
                [
                    "podman",
                    "exec",
                    "--env",
                    f"AGENT_MODEL={model}",
                    *effort_env,
                    *skill_dir_env,
                    *otel_env,
                    self._container_name,
                    *agent_args,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            rc, stream_complete = self._process_stream(proc, streaming)
            rc = self._resolve_exit_code(rc, stream_complete)
            self._wait_for_otel_flush(otel_port)
        finally:
            # A process the agent left running in the container could keep
            # writing .git through the bind mount while host git runs (post
            # gates, commit amend, push), so stop the container before
            # restoring. Once stopped the agent cannot write .git, so the
            # snapshot is released and the next run records a fresh one.
            self._halt_then_restore(self._park, release=True)
        return rc

    def _skill_dir_env_args(self) -> list[str]:
        """``--env CLAUDE_SKILL_DIR=<dir>`` for the skill this run executes, else ``[]``.

        Asks ``agentic-ci skill-dir`` in the container where the skill is
        installed. Nothing is exported without a skill name, for a harness
        that sets the variable itself (Claude Code), when the caller's
        ``extra_env`` already sets it (it reached the container at start),
        or when the lookup fails (an image whose agentic-ci predates the
        subcommand, say). Its output stays out of the log.
        """
        if (
            not is_skill_name(self.skill_name)
            or self.harness.sets_skill_dir
            or SKILL_DIR_ENV_VAR in self._extra_env
        ):
            return []
        cmd = ["podman", "exec", self._container_name, "agentic-ci", "skill-dir", self.skill_name]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=_SKILL_DIR_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            result = None
        skill_dir = parse_skill_dir(result.stdout) if result and result.returncode == 0 else None
        if skill_dir is None:
            log.detail(SKILL_DIR_ENV_VAR, "not set (skill directory not found)")
            return []
        log.detail(SKILL_DIR_ENV_VAR, "set to the installed skill directory")
        return ["--env", f"{SKILL_DIR_ENV_VAR}={skill_dir}"]

    def _halt_then_restore(self, halt, *, release=False):
        """Run *halt* to end every agent process, then restore the host's git files.

        If *halt* fails the container may still be running, and a process in
        it could plant config again after a restore, so ``.git`` is moved
        aside instead and the error propagates.
        """
        try:
            halt()
        except Exception:
            self._discard_host_git()
            raise
        self._restore_host_git(release=release)

    def _park(self):
        """Stop the container so no process the agent started survives the run.

        ``podman stop`` kills the container's PID 1 from the host, and the
        kernel then kills every other process in its PID namespace, including
        any the agent daemonized, before podman reports the container stopped.
        The container is kept, so the next :meth:`run` starts it again with
        its filesystem intact. If it cannot be stopped it is removed instead.
        """
        result = subprocess.run(
            ["podman", "stop", "--time", "0", self._container_name],
            capture_output=True,
        )
        if result.returncode == 0:
            self._parked = True
            log.section("Podman container stopped until the next run")
            return
        stderr = (result.stderr or b"").decode("utf-8", errors="replace").strip()
        log.info(f"podman stop failed ({stderr}); removing the container")
        self._parked = False
        self._remove_container()

    def _unpark(self):
        # The container is stopped, so only the host can write the workdir:
        # record its current git files before the agent can write them again.
        self._snapshot_host_git()
        subprocess.run(["podman", "start", self._container_name], check=True, capture_output=True)
        self._parked = False
        log.section("Podman container restarted")

    def stop(self):
        self._parked = False
        # Also covers a container that setup() started but run() never
        # stopped, for example when run() was not reached.
        self._halt_then_restore(self._remove_container, release=True)

    def _remove_container(self):
        result = subprocess.run(
            ["podman", "rm", "-f", self._container_name],
            capture_output=True,
        )
        if result.returncode == 0:
            log.section("Podman container stopped")
        else:
            stderr = (result.stderr or b"").decode("utf-8", errors="replace")
            if "no such container" in stderr.lower():
                log.section("No container to stop")
            else:
                raise subprocess.CalledProcessError(
                    result.returncode,
                    ["podman", "rm", "-f", self._container_name],
                    stderr=result.stderr,
                )

    def is_running(self):
        result = subprocess.run(
            [
                "podman",
                "container",
                "inspect",
                "--format",
                "{{.State.Running}}",
                self._container_name,
            ],
            capture_output=True,
            text=True,
        )
        return result.returncode == 0 and result.stdout.strip() == "true"

    def _is_local_image(self):
        """Check if the image is already available locally.

        Returns True for ``localhost/`` images (local podman builds) and
        for any image that ``podman image exists`` confirms is already
        pulled, so redundant pulls are avoided.
        """
        if self.image.startswith("localhost/"):
            return True
        result = subprocess.run(
            ["podman", "image", "exists", self.image],
            capture_output=True,
        )
        return result.returncode == 0

    def _resolve_image(self):
        if not self.image:
            env_var = self.harness.image_env_var()
            self.image = os.environ.get(env_var)
            if not self.image:
                raise RuntimeError(f"No container image specified. Use --image or set {env_var}.")
        log.detail("Image", self.image)

    def _resolve_credentials(self):
        if self._config_dir is not None:
            return

        self._config_dir = tempfile.mkdtemp(prefix="agentic-ci-podman-")

        gcloud_dir = os.path.join(self._config_dir, ".config", "gcloud", "configurations")
        os.makedirs(gcloud_dir, exist_ok=True)

        vertex_project = os.environ.get(
            "ANTHROPIC_VERTEX_PROJECT_ID",
            os.environ.get("GCP_PROJECT_ID", ""),
        )
        config_path = os.path.join(gcloud_dir, "config_default")
        with open(config_path, "w") as f:
            f.write(f"[core]\nproject = {vertex_project}\ndisable_prompts = true\n")

        creds_json, creds_source = _find_gcp_credentials()
        adc_path = os.path.join(
            self._config_dir, ".config", "gcloud", "application_default_credentials.json"
        )
        with open(adc_path, "w") as f:
            f.write(creds_json)

        log.section(f"Credentials staged ({creds_source})")

    def _build_env_args(self, env=None):
        args = list(self.harness.build_env_args(env))
        credential_env = os.environ if env is None else env
        openai_mode = self.harness.auth_mode_for_env(credential_env) == "openai"
        for key, val in self._extra_env.items():
            # run() exports the effort in effect per exec; a container-level
            # value would survive runs where effort is none.
            if key == AGENT_EFFORT_ENV_VAR:
                continue
            if key in _OPENAI_CREDENTIAL_ENV_VARS:
                if openai_mode and key not in args:
                    args.extend(["--env", key])
            elif key in _ANTHROPIC_CREDENTIAL_ENV_VARS:
                # By reference, so the value stays out of the podman argv. Not gated
                # on auth mode: OpenCode also reads ANTHROPIC_API_KEY.
                if key not in args:
                    args.extend(["--env", key])
            else:
                args.extend(["--env", f"{key}={val}"])
        return args

    def _resolve_sandbox_config(self, otel_enabled=False):
        if self._config_dir is None:
            self._config_dir = tempfile.mkdtemp(prefix="agentic-ci-podman-")
        self.harness.write_sandbox_config(self._config_dir, otel_enabled=otel_enabled)

    def _build_vol_args(self):
        vols = ["-v", f"{self.workdir}:/workspace:z"]
        if self._config_dir is not None:
            mount_target = self.harness.credential_mount_target()
            adc = os.path.join(
                self._config_dir,
                ".config",
                "gcloud",
                "application_default_credentials.json",
            )
            config = os.path.join(
                self._config_dir,
                ".config",
                "gcloud",
                "configurations",
                "config_default",
            )
            if os.path.exists(adc):
                vols.extend(
                    [
                        "-v",
                        f"{adc}:{mount_target}/.config/gcloud/application_default_credentials.json:ro,z",
                        "-v",
                        f"{config}:{mount_target}/.config/gcloud/configurations/config_default:ro,z",
                    ]
                )
            for host_path, container_path in self.harness.sandbox_config_mounts(self._config_dir):
                vols.extend(["-v", f"{host_path}:{container_path}:ro,z"])
        return vols
