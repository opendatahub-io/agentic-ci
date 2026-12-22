"""Tests for the pure routing module (no containers involved)."""

import json
from unittest import mock

import pytest

from agentic_ci.harness import ClaudeCodeHarness, OpenCodeHarness
from agentic_ci.routing import (
    DEFAULT_CLASSIFIER_MAX_TURNS,
    TIER_NAMES,
    ModelTier,
    RouteDecision,
    RouteError,
    build_classifier_prompt,
    classify,
    forced_route,
    load_route,
    resolve_model_tiers,
    route_path,
)


class StubHarness:
    """Minimal harness double exposing only what routing needs."""

    name = "Stub"

    def default_model_tiers(self):
        return {
            "low": ModelTier("stub-small", "low"),
            "medium": ModelTier("stub-mid", None),
            "high": ModelTier("stub-big", "high"),
        }

    def build_effort_args(self, effort):
        if effort is None:
            return []
        if effort not in {"low", "high"}:
            raise ValueError(f"bad effort {effort}")
        return ["--effort", effort]

    def resolve_efforts(self, effort=None, env=None, model=None):
        return effort, None


TIERS = StubHarness().default_model_tiers()
FALLBACK = ModelTier("stub-default", None)


class TestResolveModelTiers:
    def test_defaults_when_no_overrides(self):
        assert resolve_model_tiers(StubHarness(), {}) == TIERS

    def test_override_replaces_single_tier(self):
        tiers = resolve_model_tiers(StubHarness(), {"low": ModelTier("custom", "high")})
        assert tiers["low"] == ModelTier("custom", "high")
        assert tiers["medium"] == TIERS["medium"]
        assert tiers["high"] == TIERS["high"]

    def test_unknown_tier_name_raises(self):
        with pytest.raises(ValueError, match="Unknown model tier 'ultra'"):
            resolve_model_tiers(StubHarness(), {"ultra": ModelTier("x")})

    def test_empty_model_raises(self):
        with pytest.raises(ValueError, match="empty model id"):
            resolve_model_tiers(StubHarness(), {"low": ModelTier("  ")})

    def test_invalid_effort_raises_before_run(self):
        with pytest.raises(ValueError, match="bad effort turbo"):
            resolve_model_tiers(StubHarness(), {"high": ModelTier("stub-big", "turbo")})

    def test_effort_conflicting_with_model_variant_raises_before_run(self):
        with pytest.raises(ValueError, match="already sets effort 'max'"):
            resolve_model_tiers(OpenCodeHarness(), {"high": ModelTier("model#max", "high")})

    @pytest.mark.parametrize("model", ["model#bogus", "model#"])
    def test_invalid_model_variant_raises_before_run(self, model):
        with pytest.raises(ValueError, match="Unsupported OpenCode effort"):
            resolve_model_tiers(OpenCodeHarness(), {"high": ModelTier(model)})

    def test_model_variant_without_tier_effort_is_accepted(self):
        tiers = resolve_model_tiers(OpenCodeHarness(), {"high": ModelTier("model#max")})
        assert tiers["high"] == ModelTier("model#max")

    def test_real_harness_defaults_validate(self):
        tiers = resolve_model_tiers(ClaudeCodeHarness(), {})
        assert set(tiers) == set(TIER_NAMES)


class TestBuildClassifierPrompt:
    def test_contains_task_route_file_and_budget(self):
        prompt = build_classifier_prompt("Fix the typo in README", max_files=3)
        assert "Fix the typo in README" in prompt
        assert "_run/route.json" in prompt
        assert "Read at most 3 files" in prompt
        assert '"difficulty"' in prompt
        for tier in TIER_NAMES:
            assert f"- {tier}:" in prompt

    def test_default_budget(self):
        prompt = build_classifier_prompt("task")
        assert f"Read at most {DEFAULT_CLASSIFIER_MAX_TURNS} files" in prompt


class TestLoadRoute:
    def test_valid(self, tmp_path):
        path = tmp_path / "route.json"
        path.write_text(json.dumps({"difficulty": "medium", "reason": "two files"}))
        assert load_route(path) == ("medium", "two files")

    def test_normalizes_case_and_whitespace(self, tmp_path):
        path = tmp_path / "route.json"
        path.write_text(json.dumps({"difficulty": "  HIGH \n"}))
        assert load_route(path) == ("high", "")

    def test_missing_file(self, tmp_path):
        with pytest.raises(RouteError, match="not found"):
            load_route(tmp_path / "route.json")

    def test_malformed_json(self, tmp_path):
        path = tmp_path / "route.json"
        path.write_text("{not json")
        with pytest.raises(RouteError, match="not JSON"):
            load_route(path)

    def test_non_object(self, tmp_path):
        path = tmp_path / "route.json"
        path.write_text(json.dumps(["low"]))
        with pytest.raises(RouteError, match="JSON object"):
            load_route(path)

    def test_unknown_difficulty(self, tmp_path):
        path = tmp_path / "route.json"
        path.write_text(json.dumps({"difficulty": "extreme"}))
        with pytest.raises(RouteError, match="'extreme' not in"):
            load_route(path)

    def test_missing_difficulty(self, tmp_path):
        path = tmp_path / "route.json"
        path.write_text(json.dumps({"reason": "no rating"}))
        with pytest.raises(RouteError, match="not in"):
            load_route(path)

    def test_inaccessible_path_is_route_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "agentic_ci.routing.Path.is_symlink",
            mock.Mock(side_effect=PermissionError("denied")),
        )
        with pytest.raises(RouteError, match="not accessible"):
            load_route(tmp_path / "route.json")

    def test_pathological_nesting_is_route_error(self, tmp_path):
        # json.loads raises RecursionError on deeply nested input; classify()
        # must never raise on a bad route file.
        route_path(tmp_path).parent.mkdir(parents=True)
        route_path(tmp_path).write_text("[" * 20000)
        with pytest.raises(RouteError, match="not JSON"):
            load_route(route_path(tmp_path))

    def test_symlink_rejected(self, tmp_path):
        target = tmp_path / "real.json"
        target.write_text(json.dumps({"difficulty": "low"}))
        link = tmp_path / "route.json"
        link.symlink_to(target)
        with pytest.raises(RouteError, match="symlink"):
            load_route(link)

    def test_reason_truncated_and_non_string_dropped(self, tmp_path):
        path = tmp_path / "route.json"
        path.write_text(json.dumps({"difficulty": "low", "reason": "x" * 1000}))
        assert len(load_route(path)[1]) == 300
        path.write_text(json.dumps({"difficulty": "low", "reason": ["not", "a", "string"]}))
        assert load_route(path) == ("low", "")


class TestForcedRoute:
    def test_pins_tier(self):
        decision = forced_route("medium", TIERS)
        assert decision == RouteDecision(
            model="stub-mid",
            effort=None,
            tier="medium",
            source="forced",
            reason="tier forced by caller",
        )

    def test_unknown_tier_raises(self):
        with pytest.raises(ValueError, match="Unknown model tier"):
            forced_route("ultra", TIERS)


class FakeRun:
    """Records classifier invocations and optionally writes the route file.

    ``script`` is an optional list of per-call overrides (``rc``,
    ``difficulty``, ``raw``, ``raise_exc``), consumed one per call; calls
    past its end fall back to the fixed attributes.
    """

    def __init__(self, work_dir, *, difficulty=None, rc=0, raise_exc=None, raw=None, script=None):
        self.work_dir = work_dir
        self.difficulty = difficulty
        self.rc = rc
        self.raise_exc = raise_exc
        self.raw = raw
        self.script = list(script) if script else None
        self.calls = []

    def __call__(self, prompt, *, model, effort=None, extra_args=None, output_file=None):
        self.calls.append(
            {
                "prompt": prompt,
                "model": model,
                "effort": effort,
                "extra_args": extra_args,
                "output_file": output_file,
            }
        )
        rc = self.rc
        difficulty = self.difficulty
        raw = self.raw
        raise_exc = self.raise_exc
        # A step can also model an attempt that dies before its tee opens
        # (write=False).
        write = True
        if self.script:
            step = self.script.pop(0)
            rc = step.get("rc", rc)
            difficulty = step.get("difficulty", difficulty)
            raw = step.get("raw", raw)
            raise_exc = step.get("raise_exc", raise_exc)
            write = step.get("write", write)
        if output_file is not None and write:
            output_file.write_text(f"stream of call {len(self.calls)}\n")
        # The route-file write happens before the raise, so a step can model
        # an agent that wrote its route file and then died.
        if raw is not None:
            route_path(self.work_dir).write_text(raw)
        elif difficulty is not None:
            route_path(self.work_dir).write_text(
                json.dumps({"difficulty": difficulty, "reason": "because"})
            )
        if raise_exc:
            raise raise_exc
        return rc


def _classify(run, work_dir, **overrides):
    kwargs = {
        "work_dir": work_dir,
        "task_prompt": "Do the task",
        "tiers": TIERS,
        "classifier_model": "stub-default",
        "classifier_effort": "low",
        "classifier_args": ["--max-turns", "4"],
        "fallback": FALLBACK,
    }
    kwargs.update(overrides)
    return classify(run, **kwargs)


class TestClassify:
    def test_success_maps_difficulty_to_tier(self, tmp_path):
        run = FakeRun(tmp_path, difficulty="high")
        decision = _classify(run, tmp_path)
        assert decision == RouteDecision(
            model="stub-big", effort="high", tier="high", source="classifier", reason="because"
        )

    def test_classifier_invocation_shape(self, tmp_path):
        run = FakeRun(tmp_path, difficulty="low")
        _classify(run, tmp_path)
        call = run.calls[0]
        assert call["model"] == "stub-default"
        assert call["effort"] == "low"
        assert call["extra_args"] == ["--max-turns", "4"]
        assert call["output_file"] == tmp_path / "_run" / "classifier-output.txt"
        assert "Do the task" in call["prompt"]
        assert "_run/route.json" in call["prompt"]

    def test_empty_classifier_args_passed_as_none(self, tmp_path):
        run = FakeRun(tmp_path, difficulty="low")
        _classify(run, tmp_path, classifier_args=[])
        assert run.calls[0]["extra_args"] is None

    def test_custom_prompt_builder(self, tmp_path):
        run = FakeRun(tmp_path, difficulty="low")
        _classify(run, tmp_path, prompt_builder=lambda task: f"RATE: {task}")
        assert run.calls[0]["prompt"] == "RATE: Do the task"

    def test_stale_route_file_removed_before_run(self, tmp_path):
        route_path(tmp_path).parent.mkdir(parents=True)
        route_path(tmp_path).write_text(json.dumps({"difficulty": "high"}))
        run = FakeRun(tmp_path)  # writes nothing
        decision = _classify(run, tmp_path)
        assert decision.source == "fallback"
        assert "not found" in decision.reason

    def test_nonzero_exit_falls_back(self, tmp_path):
        run = FakeRun(tmp_path, rc=137)  # killed before writing the route file
        decision = _classify(run, tmp_path)
        assert decision == RouteDecision(
            model="stub-default",
            effort=None,
            tier=None,
            source="fallback",
            reason="classifier exited with code 137",
        )

    def test_exception_falls_back(self, tmp_path):
        run = FakeRun(tmp_path, raise_exc=RuntimeError("boom"))
        decision = _classify(run, tmp_path)
        assert decision.source == "fallback"
        assert decision.model == "stub-default"
        assert "boom" in decision.reason

    def test_invalid_route_falls_back(self, tmp_path):
        run = FakeRun(tmp_path, raw=json.dumps({"difficulty": "extreme"}))
        decision = _classify(run, tmp_path)
        assert decision.source == "fallback"
        assert "extreme" in decision.reason

    def test_fallback_uses_fallback_effort(self, tmp_path):
        run = FakeRun(tmp_path, rc=1)
        decision = _classify(run, tmp_path, fallback=ModelTier("big", "high"))
        assert (decision.model, decision.effort) == ("big", "high")

    def test_transient_failure_is_retried(self, tmp_path):
        # The killed first attempt leaves no route file, so it is retried.
        run = FakeRun(
            tmp_path,
            difficulty="low",
            script=[{"rc": 137, "difficulty": None}, {"rc": 0}],
        )
        decision = _classify(run, tmp_path)
        assert decision.source == "classifier"
        assert decision.tier == "low"
        assert len(run.calls) == 2

    def test_negative_signal_exit_is_transient(self, tmp_path):
        # The local backend's Popen reports a killed agent as -9, not 137.
        run = FakeRun(
            tmp_path,
            difficulty="low",
            script=[{"rc": -9, "difficulty": None}, {"rc": 0}],
        )
        decision = _classify(run, tmp_path)
        assert decision.source == "classifier"
        assert len(run.calls) == 2

    def test_stale_stream_from_earlier_decision_is_not_archived(self, tmp_path):
        # An earlier decision left classifier-output.txt behind; an attempt
        # that dies before its tee opens must not archive that stale stream
        # as its own evidence.
        run_dir = tmp_path / "_run"
        run_dir.mkdir()
        (run_dir / "classifier-output.txt").write_text("earlier decision\n")
        run = FakeRun(
            tmp_path,
            script=[
                {"rc": 0, "raise_exc": RuntimeError("backend hiccup"), "write": False},
                {"rc": 0, "difficulty": "low"},
            ],
        )
        decision = _classify(run, tmp_path)
        assert decision.source == "classifier"
        assert not (run_dir / "classifier-output.txt.attempt-1").exists()
        assert (run_dir / "classifier-output.txt").read_text() == "stream of call 2\n"

    def test_retry_preserves_failed_attempt_stream(self, tmp_path):
        # The killed attempt's raw stream is the evidence for the kill; the
        # retry's tee must not destroy it.
        run = FakeRun(
            tmp_path,
            difficulty="low",
            script=[{"rc": 137, "difficulty": None}, {"rc": 0}],
        )
        decision = _classify(run, tmp_path)
        assert decision.source == "classifier"
        run_dir = tmp_path / "_run"
        assert (run_dir / "classifier-output.txt").read_text() == "stream of call 2\n"
        assert (run_dir / "classifier-output.txt.attempt-1").read_text() == ("stream of call 1\n")

    def test_killed_attempt_with_valid_route_file_is_used(self, tmp_path):
        # The route file is per decision, not per attempt: an agent killed
        # after writing a complete rating still produced the evidence (and
        # on OpenShell the sandbox's copy survives a host-side unlink, so a
        # per-attempt unlink could not be enforced across backends anyway).
        run = FakeRun(tmp_path, difficulty="low", rc=137)
        decision = _classify(run, tmp_path)
        assert decision.source == "classifier"
        assert decision.tier == "low"
        assert len(run.calls) == 1

    def test_deterministic_exit_is_not_retried(self, tmp_path):
        run = FakeRun(tmp_path, rc=1)  # writes nothing
        decision = _classify(run, tmp_path)
        assert decision.source == "fallback"
        assert len(run.calls) == 1

    def test_clean_error_exit_with_route_file_is_not_trusted(self, tmp_path):
        # A clean non-zero exit is the CLI reporting a failure it understood;
        # its artifacts stay untrusted, as before the retry existed.
        run = FakeRun(tmp_path, difficulty="low", rc=1)
        decision = _classify(run, tmp_path)
        assert decision.source == "fallback"
        assert len(run.calls) == 1

    def test_clean_exit_without_route_file_is_not_retried(self, tmp_path):
        run = FakeRun(tmp_path)  # rc=0, writes nothing
        decision = _classify(run, tmp_path)
        assert decision.source == "fallback"
        assert "not found" in decision.reason
        assert len(run.calls) == 1

    def test_failed_attempts_are_retried_until_max_attempts(self, tmp_path):
        run = FakeRun(tmp_path, rc=137)
        decision = _classify(run, tmp_path, max_attempts=3)
        assert decision.source == "fallback"
        assert "code 137" in decision.reason
        assert len(run.calls) == 3

    def test_written_route_file_ends_the_decision_without_retry(self, tmp_path):
        # The first attempt writes a valid route file and then dies (the run
        # raises). The rating is this decision's evidence, so it is used as
        # is: no retry is spent re-asking a question that was already
        # answered. Once a valid file exists, the decision is complete.
        run = FakeRun(
            tmp_path,
            script=[
                {"rc": 0, "difficulty": "low", "raise_exc": RuntimeError("backend hiccup")},
                {"rc": 0, "difficulty": None},
            ],
        )
        decision = _classify(run, tmp_path)
        assert decision.source == "classifier"
        assert decision.tier == "low"
        assert len(run.calls) == 1

    def test_unclearable_route_file_falls_back(self, tmp_path):
        # classify never raises on classifier failure, not even when the
        # stale route file cannot be removed: a symlink planted at _run
        # must not be followed, so the file counts as unclearable.
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "route.json").write_text('{"difficulty": "low"}')
        (tmp_path / "_run").symlink_to(outside)
        run = FakeRun(tmp_path, difficulty="low")
        decision = _classify(run, tmp_path)
        assert decision.source == "fallback"
        assert "could not be cleared" in decision.reason
        assert run.calls == []
        assert (outside / "route.json").read_text() == '{"difficulty": "low"}'

    def test_untrusted_killed_attempts_ignore_route_file(self, tmp_path):
        # trust_killed_attempts=False restores the pre-retry behavior for
        # callers that could not clear the execution environment's copy.
        run = FakeRun(
            tmp_path,
            difficulty="low",
            script=[{"rc": 137}, {"rc": 0, "difficulty": None}],
        )
        decision = _classify(run, tmp_path, trust_killed_attempts=False)
        assert decision.source == "fallback"
        assert len(run.calls) == 2

    def test_single_attempt_config(self, tmp_path):
        run = FakeRun(tmp_path, rc=137)
        decision = _classify(run, tmp_path, max_attempts=1)
        assert decision.source == "fallback"
        assert len(run.calls) == 1

    def test_invalid_max_attempts_raises(self, tmp_path):
        run = FakeRun(tmp_path)
        with pytest.raises(ValueError, match="max_attempts"):
            _classify(run, tmp_path, max_attempts=0)


def test_route_decision_to_dict():
    decision = RouteDecision(model="m", effort=None, tier="low", source="classifier", reason="r")
    assert decision.to_dict() == {
        "model": "m",
        "effort": None,
        "tier": "low",
        "source": "classifier",
        "reason": "r",
    }
