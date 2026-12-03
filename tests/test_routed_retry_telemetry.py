"""Telemetry survival across run_routed_skill() retries, with real sessions.

The FakeSession-based tests in test_skill_routing.py replace _AgentSession
entirely, so they cannot see what a retry does to ``_run/claude-otel.jsonl``:
every session's collector recreates that file, which used to wipe the
``skill.routed`` event recorded for an earlier attempt. These tests run the
real session (real OTEL collector, synthetic root span injection) against a
stub backend whose skill run is SIGKILLed once, then succeeds — the transient
retry path ``run_skill`` takes for exit code 137.
"""

import json
from unittest import mock

from agentic_ci.harness import create_harness
from agentic_ci.routing import route_path
from agentic_ci.skill import SkillConfig, run_routed_skill


class KilledOnceBackend:
    """Stub backend: classifier succeeds, first skill run dies with 137."""

    collector_bind_address = "127.0.0.1"
    skill_runs = 0

    def __init__(self, *args, **kwargs):
        self.output_file = None
        self.verdict_path = None
        self.validate_after_run = True
        self.run_dir = None
        self.skill_name = None

    def setup(self, otel_port=None):
        pass

    def clear_workdir_file(self, relpath):
        return True

    def run(
        self,
        prompt,
        model,
        otel_port=None,
        traceparent=None,
        effort=None,
        extra_args=None,
        streaming=True,
        **kwargs,
    ):
        if "TASK TO RATE" in prompt:
            route_path(self.work_dir).write_text(json.dumps({"difficulty": "low", "reason": "r"}))
            return 0
        KilledOnceBackend.skill_runs += 1
        if KilledOnceBackend.skill_runs == 1:
            return 137
        (self.work_dir / "verdict.json").write_text('{"verdict": "committed"}')
        return 0

    def stop(self):
        pass


def _spans(log_file):
    spans = []
    for line in log_file.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if record.get("path") != "/v1/traces":
            continue
        for rs in record["payload"].get("resourceSpans", []):
            for ss in rs.get("scopeSpans", []):
                spans.extend(ss.get("spans", []))
    return spans


def _attr(span, key):
    for attr in span.get("attributes", []):
        if attr.get("key") == key:
            return attr.get("value", {}).get("stringValue")
    return None


def test_transient_retry_keeps_routed_event_and_root_span(tmp_path):
    KilledOnceBackend.skill_runs = 0
    KilledOnceBackend.work_dir = tmp_path
    harness = create_harness("opencode")
    config = SkillConfig(
        skill_name="test-skill",
        backend_name="podman",
        harness_name="opencode",
        prompt_builder=lambda **kwargs: "do the task",
        verdict_loader=lambda wd: json.loads((wd / "verdict.json").read_text()),
    )
    with (
        mock.patch("agentic_ci.skill.create_backend", KilledOnceBackend),
        mock.patch("agentic_ci.skill.create_harness", return_value=harness),
    ):
        result = run_routed_skill(
            config, ticket_key="TEST-1", work_dir=tmp_path, config_dir=tmp_path
        )

    # The retry succeeded, exactly as in the e2e failure: rc=0, verdict
    # written, classifier decision reused.
    assert result.rc == 0
    assert result.route.source == "classifier"
    assert KilledOnceBackend.skill_runs == 2

    spans = _spans(tmp_path / "_run" / "claude-otel.jsonl")
    routed = [s for s in spans if s.get("name") == "skill.routed"]
    roots = [s for s in spans if not s.get("parentSpanId")]
    root_ids = {s.get("spanId") for s in roots}
    model_roots = [s for s in roots if _attr(s, "agent.model") is not None]

    # Before the fix, the retry's fresh collector wiped the log and the
    # routed event was never re-recorded, leaving no event and no root span.
    assert len(routed) == 1
    assert routed[0].get("parentSpanId") in root_ids
    assert model_roots
    # The root span carries the routed tier's model (the e2e root_span_model
    # check), not the session default.
    assert any(_attr(s, "agent.model") == result.route.model for s in model_roots)
