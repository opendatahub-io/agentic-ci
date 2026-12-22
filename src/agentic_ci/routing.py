"""Difficulty-based model routing for skill runs.

The router asks an agent (running on the harness default model, inside the
same sandbox as the real run) to rate a task as ``low``, ``medium`` or
``high`` difficulty and to write that rating to ``_run/route.json``. The
host then maps the rating to a :class:`ModelTier` (a model id plus a default
reasoning effort) and runs the actual skill on it.

This module is pure: it knows nothing about backends or containers. The
caller supplies a :class:`RunCallable` that performs one agent invocation,
which keeps :func:`classify` testable without a sandbox.

Every classifier failure falls back to the caller-supplied default tier (one
retry by default), so routing can never make a run worse than an unrouted one.
"""

from __future__ import annotations

import json
import logging
import signal
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from agentic_ci.fsutil import rename_sibling, unlink_under
from agentic_ci.models import ModelTier

if TYPE_CHECKING:
    from agentic_ci.harness import Harness

__all__ = [
    "CLASSIFIER_OUTPUT_FILENAME",
    "DEFAULT_CLASSIFIER_ATTEMPTS",
    "DEFAULT_CLASSIFIER_MAX_TURNS",
    "ModelTier",
    "ROUTE_FILENAME",
    "RouteDecision",
    "RouteError",
    "RunCallable",
    "TIER_NAMES",
    "TRANSIENT_EXIT_CODES",
    "build_classifier_prompt",
    "classify",
    "forced_route",
    "load_route",
    "resolve_model_tiers",
    "route_path",
]

log = logging.getLogger(__name__)

TIER_NAMES: tuple[str, ...] = ("low", "medium", "high")
"""Difficulty tiers, from cheapest to strongest."""

DEFAULT_CLASSIFIER_MAX_TURNS = 10
"""Default turn cap for the classifier run (only enforced where the CLI supports it)."""

DEFAULT_CLASSIFIER_ATTEMPTS = 2
"""Attempts per classifier decision; a transiently killed run is retried once."""

TRANSIENT_EXIT_CODES = frozenset({124, 137, 143, -signal.SIGKILL, -signal.SIGTERM})
"""Exit codes worth retrying: timeout (124) and the signals SIGKILL and
SIGTERM, both as a shell reports them (137, 143) and as a directly exec'd
process reports them to ``Popen.returncode`` (-9, -15, the local backend)."""

ROUTE_FILENAME = "route.json"
"""File the classifier writes under ``<work_dir>/_run/``."""

CLASSIFIER_OUTPUT_FILENAME = "classifier-output.txt"
"""Raw classifier stream, written under ``<work_dir>/_run/``."""

_REASON_MAX_LENGTH = 300

CLASSIFIER_PROMPT_TEMPLATE = """\
You are a triage step that rates how difficult a task is for an autonomous \
coding agent. Do NOT perform the task. Do NOT modify any file other than the \
route file named below. Do NOT run commands that change state (no git commit, \
no package installs, no builds).

You may read files and directories (including the .context/ directory, if \
present) to gauge the scope of the task. Read at most {max_files} files.

Rate the task with exactly one of these difficulty levels:

- low: a localized change with a clear specification, touching one or two \
files, no design decisions, no investigation needed.
- medium: a multi-file change with a clear specification, or a change that \
needs moderate investigation to locate the right place.
- high: ambiguous requirements, a cross-cutting refactor, an unfamiliar \
subsystem, or debugging with an unclear root cause.

When you have decided, write exactly this JSON (and nothing else) to the file \
`{route_file}` relative to the current working directory, then stop:

{{"difficulty": "<low|medium|high>", "reason": "<one sentence>"}}

--- TASK TO RATE ---
{task_prompt}
--- END TASK ---
"""


@dataclass(frozen=True)
class RouteDecision:
    """Outcome of routing one skill run.

    ``source`` is ``"classifier"`` when the agent's rating was used,
    ``"forced"`` when the caller pinned a tier, and ``"fallback"`` when the
    classifier failed and the default model was used instead. ``tier`` is
    ``None`` on fallback.
    """

    model: str
    effort: str | None
    tier: str | None
    source: str
    reason: str = ""

    def to_dict(self) -> dict:
        """Return a plain dict (for telemetry and consumers)."""
        return asdict(self)


class RouteError(ValueError):
    """Raised when the classifier's route file is missing, malformed, or invalid."""


class RunCallable(Protocol):
    """One agent invocation inside an already-prepared sandbox."""

    def __call__(
        self,
        prompt: str,
        *,
        model: str,
        effort: str | None = None,
        extra_args: list[str] | None = None,
        output_file: Path | None = None,
    ) -> int: ...


def route_path(work_dir: Path) -> Path:
    """Return the path of the classifier's route file for *work_dir*."""
    return Path(work_dir) / "_run" / ROUTE_FILENAME


def resolve_model_tiers(
    harness: Harness, overrides: Mapping[str, ModelTier]
) -> dict[str, ModelTier]:
    """Overlay *overrides* on the harness default tier map and validate it.

    Raises ``ValueError`` for an unknown tier name, an empty model id, an
    effort value the harness rejects (in the tier or in its model id), or an
    effort that conflicts with the one the tier's model id carries, so
    configuration errors surface before any container is started.
    """
    tiers = dict(harness.default_model_tiers())
    for name, tier in overrides.items():
        if name not in TIER_NAMES:
            raise ValueError(f"Unknown model tier {name!r}; expected one of {TIER_NAMES}")
        tiers[name] = tier
    for name in TIER_NAMES:
        tier = tiers.get(name)
        if tier is None:
            raise ValueError(f"Harness {harness.name} defines no {name!r} model tier")
        if not tier.model or not tier.model.strip():
            raise ValueError(f"Model tier {name!r} has an empty model id")
        # Validates the effort value for this harness; raises ValueError when invalid.
        harness.build_effort_args(tier.effort)
        # The model id can carry an effort of its own: reject one that differs
        # from the tier's, and validate the one the run will use. ``env={}``
        # keeps this a check of the tier alone.
        effort, _ = harness.resolve_efforts(tier.effort, env={}, model=tier.model)
        harness.build_effort_args(effort)
    return tiers


def build_classifier_prompt(
    task_prompt: str,
    *,
    route_file: str = f"_run/{ROUTE_FILENAME}",
    max_files: int = DEFAULT_CLASSIFIER_MAX_TURNS,
) -> str:
    """Build the prompt that asks the agent to rate *task_prompt*."""
    return CLASSIFIER_PROMPT_TEMPLATE.format(
        task_prompt=task_prompt, route_file=route_file, max_files=max_files
    )


def load_route(path: Path) -> tuple[str, str]:
    """Read the classifier's route file and return ``(difficulty, reason)``.

    Raises :class:`RouteError` when the file is missing, is a symlink, is not
    a JSON object, or names a difficulty outside :data:`TIER_NAMES`. An
    unreadable path (a permission error, say) is also a :class:`RouteError`,
    so a bad classifier output can never make :func:`classify` raise.
    """
    path = Path(path)
    try:
        is_symlink = path.is_symlink()
        is_file = path.is_file()
    except OSError as exc:
        raise RouteError(f"route file not accessible: {exc}") from exc
    if is_symlink:
        raise RouteError(f"route file is a symlink: {path}")
    if not is_file:
        raise RouteError(f"route file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        # RecursionError: a pathologically nested file also fails to decode.
        raise RouteError(f"route file unreadable or not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise RouteError("route file must contain a JSON object")
    difficulty = str(data.get("difficulty", "")).strip().lower()
    if difficulty not in TIER_NAMES:
        raise RouteError(f"route file difficulty {data.get('difficulty')!r} not in {TIER_NAMES}")
    reason = data.get("reason", "")
    if not isinstance(reason, str):
        reason = ""
    return difficulty, reason[:_REASON_MAX_LENGTH]


def forced_route(tier: str, tiers: Mapping[str, ModelTier]) -> RouteDecision:
    """Return a decision that pins *tier* without running the classifier."""
    if tier not in tiers:
        raise ValueError(f"Unknown model tier {tier!r}; expected one of {TIER_NAMES}")
    chosen = tiers[tier]
    return RouteDecision(
        model=chosen.model,
        effort=chosen.effort,
        tier=tier,
        source="forced",
        reason="tier forced by caller",
    )


def classify(
    run: RunCallable,
    *,
    work_dir: Path,
    task_prompt: str,
    tiers: Mapping[str, ModelTier],
    classifier_model: str,
    classifier_effort: str | None,
    classifier_args: list[str],
    fallback: ModelTier,
    prompt_builder: Callable[[str], str] | None = None,
    max_attempts: int = DEFAULT_CLASSIFIER_ATTEMPTS,
    trust_killed_attempts: bool = True,
) -> RouteDecision:
    """Run the classifier and map its rating to a :class:`RouteDecision`.

    *run* performs one agent invocation. The classifier prompt is built by
    *prompt_builder* (default :func:`build_classifier_prompt`) from
    *task_prompt*. The route file is per decision, not per attempt: a valid
    file written by an attempt that exited cleanly or was killed
    transiently (a signal or timeout exit, or a raised run) is accepted,
    because a killed agent can leave a complete rating behind and on the
    OpenShell backend the sandbox's copy survives a host-side unlink. A
    clean non-zero exit keeps its artifacts untrusted. An attempt that died
    transiently without leaving a valid file is retried until
    *max_attempts* attempts were made. A deterministic failure (a clean
    non-zero exit, or a route file missing or invalid after a clean exit)
    falls back immediately, so a cleanly failing classifier never doubles
    the routing cost. With ``trust_killed_attempts=False`` a route file
    counts only after a clean exit (the pre-retry behavior), for callers
    that could not clear an earlier run's copy of it from the execution
    environment. When every attempt fails, a warning is logged and a
    ``"fallback"`` decision using *fallback* is returned; this function
    never raises on classifier failure.
    """
    if max_attempts < 1:
        raise ValueError(f"max_attempts must be at least 1, got {max_attempts}")
    work_dir = Path(work_dir)
    run_dir = work_dir / "_run"
    run_dir.mkdir(parents=True, exist_ok=True)
    route_file = route_path(work_dir)

    prompt = (prompt_builder or build_classifier_prompt)(task_prompt)
    output_file = run_dir / CLASSIFIER_OUTPUT_FILENAME

    failure: str | None = None
    attempts_made = 0
    for attempt in range(1, max_attempts + 1):
        attempts_made = attempt
        failure = None
        retryable = False
        trust_route_file = True

        # A file from a previous decision must never be mistaken for this
        # one's rating. Files written by this decision's own attempts are
        # kept, unless the caller could not clear the execution
        # environment's copy (trust_killed_attempts=False): then every
        # attempt starts clean, as before the retry existed. The removal
        # does not follow symlinks planted at directories inside the
        # workdir (the agent can write it), and an unclearable file falls
        # back rather than raise: classify never raises on classifier
        # failure.
        if attempt == 1 or not trust_killed_attempts:
            reason = unlink_under(work_dir, f"_run/{ROUTE_FILENAME}")
            if reason is not None:
                failure = f"route file could not be cleared: {reason}"
                break
            if attempt == 1:
                # A stale classifier stream from an earlier decision must
                # not be archived as this decision's attempt evidence; the
                # first attempt's tee recreates the file.
                unlink_under(work_dir, f"_run/{CLASSIFIER_OUTPUT_FILENAME}")

        try:
            rc = run(
                prompt,
                model=classifier_model,
                effort=classifier_effort,
                extra_args=list(classifier_args) or None,
                output_file=output_file,
            )
        except Exception as exc:
            failure = f"classifier raised: {exc}"
            retryable = True
            trust_route_file = trust_killed_attempts
        else:
            if rc != 0:
                failure = f"classifier exited with code {rc}"
                retryable = rc in TRANSIENT_EXIT_CODES
                # A clean non-zero exit is the CLI reporting a failure it
                # understood; its artifacts stay untrusted, as before.
                trust_route_file = retryable and trust_killed_attempts

        if trust_route_file:
            try:
                difficulty, reason = load_route(route_file)
            except RouteError as exc:
                if failure is None:
                    failure = str(exc)
            else:
                chosen = tiers[difficulty]
                log.info(
                    "Routed to tier %s (model=%s, effort=%s): %s",
                    difficulty,
                    chosen.model,
                    chosen.effort,
                    reason,
                )
                return RouteDecision(
                    model=chosen.model,
                    effort=chosen.effort,
                    tier=difficulty,
                    source="classifier",
                    reason=reason,
                )

        if not retryable or attempt >= max_attempts:
            break
        # Keep the failed attempt's raw stream under an attempt-specific
        # name: it is the evidence for the transient kill, and the next
        # attempt's tee replaces the canonical file. The rename follows no
        # symlinks (rename_sibling), so an agent-planted _run cannot move
        # it outside the workdir.
        rename_sibling(
            work_dir,
            f"_run/{CLASSIFIER_OUTPUT_FILENAME}",
            f"{CLASSIFIER_OUTPUT_FILENAME}.attempt-{attempt}",
        )
        log.warning(
            "Classifier attempt %d/%d failed (%s), retrying",
            attempt,
            max_attempts,
            failure,
        )

    log.warning(
        "Model routing fell back to %s after %d attempt(s): %s",
        fallback.model,
        attempts_made,
        failure,
    )
    return RouteDecision(
        model=fallback.model,
        effort=fallback.effort,
        tier=None,
        source="fallback",
        reason=failure[:_REASON_MAX_LENGTH] if failure else "classifier failed",
    )
