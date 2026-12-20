"""Unit tests for WP3 Part A live debate & Phase 4 stage event streaming."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import jsonschema

from debate.debate_manager import DebateManager
from shared.subjects import SUBJECT_PHASE3_DEBATE_TURN, SUBJECT_PHASE4_STAGE
from transport.processing_worker import LiveStreamEventPublisher


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_debate_manager_emits_events_and_isolates_callback_errors():
    """DebateManager emits structured events and never fails if on_event raises."""
    events = []

    def _on_event(ev_type, data):
        events.append((ev_type, data))
        if ev_type == "agent_turn":
            raise RuntimeError("simulated stream failure")

    with patch("debate.debate_manager.warmup_scoring_engine"), \
         patch("debate.debate_manager.Optimist") as MockOpt, \
         patch("debate.debate_manager.Critic") as MockCrit, \
         patch("debate.debate_manager.FactChecker") as MockFC, \
         patch("debate.debate_manager.Orchestrator") as MockOrch, \
         patch("debate.debate_manager.calculate_deterministic_confidence") as mock_score, \
         patch("debate.debate_manager.DebateLogger") as MockLogger:

        fake_resp = json.dumps({
            "rca": "PostgreSQL connection pool exhausted",
            "component": "postgres-db",
            "confidence": 0.9,
            "action_commands": ["ALTER SYSTEM SET max_connections = 200;"],
            "catalog_intent": "postgres.setting.update",
        })
        for cls in (MockOpt, MockCrit, MockFC):
            inst = cls.return_value
            inst.think_detailed_async = AsyncMock(
                return_value={"prompt": "p", "response": fake_resp, "latency": 0.12}
            )

        MockOrch.return_value.synthesize_detailed_async = AsyncMock(
            return_value={
                "solution": {
                    "primary_component": "postgres-db",
                    "consensus_rc": "PostgreSQL connection pool exhausted",
                    "confidence": 0.9,
                    "intent": {
                        "intent_type": "postgres.setting.update",
                        "mode": "MUTATE_REVERSIBLE",
                        "target_ref": {"kind": "database", "canonical_name": "postgres-db"},
                        "parameters": {"setting_name": "max_connections", "value": "200"},
                    },
                },
                "confidence_score": 0.9,
                "prompt": "p",
                "latency": 0.1,
            }
        )
        mock_score.return_value = (
            90.0,
            {
                "safety_violation": False,
                "semantic_similarity": 0.92,
                "breakdown": {"consensus": 0.9},
            },
        )
        MockLogger.return_value.save.return_value = ("log.json", "log.md")

        dm = DebateManager(on_event=_on_event)
        result = asyncio.run(dm.run_async("PostgreSQL connection slots exhausted"))

    assert result["phase3_status"] == "COMPLETED"
    types = [t for t, _ in events]
    assert "agent_turn" in types
    assert "orchestrator" in types
    assert "score" in types
    assert "tier" in types


def test_live_stream_event_publisher_sequence_lineage_and_schemas():
    """LiveStreamEventPublisher chains parent_event_id, increments seq, validates schemas, and tolerates NATS errors."""
    p3_schema = json.loads((REPO_ROOT / "shared" / "contracts" / "phase3_debate_turn_v1.schema.json").read_text(encoding="utf-8"))
    p4_schema = json.loads((REPO_ROOT / "shared" / "contracts" / "phase4_stage_v1.schema.json").read_text(encoding="utf-8"))

    published = []

    async def _publish(subject, envelope):
        published.append((subject, envelope))
        if len(published) == 2:
            raise ConnectionError("NATS temporary disconnect")
        return MagicMock(stream="AUTOSRE", seq=len(published))

    pub = MagicMock()
    pub.publish_event = AsyncMock(side_effect=_publish)

    stream_pub = LiveStreamEventPublisher(
        publisher=pub,
        root_event_id="evt_11111111111111111111111111111111",
        parent_event_id="evt_00000000000000000000000000000000",
        correlation_id="corr_22222222222222222222222222222222",
        incident_id="order-service_51",
    )

    async def _run():
        await stream_pub.emit("agent_turn", {"agent": "optimist", "iteration": 1, "confidence": 0.9})
        await stream_pub.emit("score", {"iteration": 1, "confidence": 90.0})
        await stream_pub.emit("phase4_stage", {"stage": "attestation", "status": "VERIFIED", "reason_code": "ATTESTED", "duration_ms": 12.0, "attempted": True})

    asyncio.run(_run())

    assert len(published) == 3
    s1, e1 = published[0]
    s2, e2 = published[1]
    s3, e3 = published[2]

    assert s1 == SUBJECT_PHASE3_DEBATE_TURN
    assert s2 == SUBJECT_PHASE3_DEBATE_TURN
    assert s3 == SUBJECT_PHASE4_STAGE

    assert e1["payload"]["seq"] == 1
    assert e2["payload"]["seq"] == 2
    assert e3["payload"]["seq"] == 3

    assert e1["parent_event_id"] == "evt_00000000000000000000000000000000"
    assert e2["parent_event_id"] == e1["event_id"]
    assert e3["parent_event_id"] == e2["event_id"]

    jsonschema.validate(e1, p3_schema)
    jsonschema.validate(e2, p3_schema)
    jsonschema.validate(e3, p4_schema)


def test_subprocess_stream_parser_ignores_midline_and_invalid_json(tmp_path):
    """_run_pipeline_subprocess only parses lines starting at column 0 with [STREAM_EVENT] and valid JSON."""
    from transport.processing_worker import Laptop2ProcessingWorker

    worker = Laptop2ProcessingWorker(state_db_path=str(tmp_path / "db.sqlite"))
    fake_stdout = "\n".join([
        'normal log containing [STREAM_EVENT] {"type":"agent_turn","data":{"agent":"fake"}} mid-line',
        '[STREAM_EVENT] {not-valid-json',
        '[STREAM_EVENT] {"type":"agent_turn","data":{"agent":"optimist","note":"utf8-✓"}}',
    ]) + "\n"

    fake_proc = MagicMock()
    fake_proc.stdout = iter(fake_stdout.splitlines(keepends=True))
    fake_proc.stderr = MagicMock()
    fake_proc.stderr.read.return_value = ""
    fake_proc.wait.return_value = 0

    captured = []
    with patch("transport.processing_worker.subprocess.Popen", return_value=fake_proc) as mock_popen:
        rc, _, _, _ = worker._run_pipeline_subprocess(
            "dummy.json",
            on_stream_event=lambda t, d: captured.append((t, d)),
        )

    assert rc == 0
    assert captured == [("agent_turn", {"agent": "optimist", "note": "utf8-✓"})]
    _, kwargs = mock_popen.call_args
    assert kwargs["env"]["PYTHONUNBUFFERED"] == "1"
    assert kwargs["env"]["PYTHONIOENCODING"] == "utf-8"
    assert kwargs["encoding"] == "utf-8"


def test_live_stream_publisher_counts_failed_publishes():
    """LiveStreamEventPublisher increments failed_count when publish_event raises."""
    from transport.processing_worker import LiveStreamEventPublisher

    class FlakyPub:
        def __init__(self):
            self.calls = 0

        async def publish_event(self, subject, envelope):
            self.calls += 1
            if self.calls % 2 == 1:
                raise RuntimeError("nats disconnected")

    stream_pub = LiveStreamEventPublisher(
        publisher=FlakyPub(),
        root_event_id="evt_" + "0" * 32,
        parent_event_id="evt_" + "0" * 32,
        correlation_id="corr_" + "0" * 32,
        incident_id="case_01",
    )

    async def run():
        await stream_pub.emit("agent_turn", {"agent": "optimist"})
        await stream_pub.emit("agent_turn", {"agent": "critic"})
        await stream_pub.emit("phase4_stage", {"stage": "replay"})

    asyncio.run(run())
    assert stream_pub.seq == 3
    assert stream_pub.failed_count == 2


def test_orchestrator_maps_demo_scenarios_to_phase4_intents():
    """Orchestrator.map_to_phase4_intent maps unmapped worker intents for DB pool & service latency."""
    import sys
    debate_dir = REPO_ROOT / "debate"
    if str(debate_dir) not in sys.path:
        sys.path.insert(0, str(debate_dir))
    from orchestrator import Orchestrator

    pg_sol = {"primary_component": "postgres-db", "intent": {"intent_type": "workload.replicas.scale", "target_ref": {"kind": "container", "canonical_name": "postgres-db"}, "parameters": {}}}
    pg_res = Orchestrator.map_to_phase4_intent(
        pg_sol,
        {"fact_checker": {"catalog_intent": 'workload.resources.patch: {"service":"postgres-db","resource":"max_connections","value":200}', "rca": "PostgreSQL connection pool exhaustion"}},
    )
    assert pg_res["intent"]["intent_type"] == "postgres.setting.update"
    assert pg_res["intent"]["target_ref"]["canonical_name"] == "postgres-db"

    pay_sol = {"primary_component": "payment-service", "intent": {"intent_type": "NO_SUPPORTED_ACTION", "target_ref": {"kind": "container", "canonical_name": "payment-service"}, "parameters": {}}}
    pay_res = Orchestrator.map_to_phase4_intent(
        pay_sol,
        {"optimist": {"primary_component": "payment-service", "rca": "High latency on payment-service"}},
    )
    assert pay_res["intent"]["intent_type"] == "container.restart"
    assert pay_res["intent"]["target_ref"]["canonical_name"] == "payment-service"


def test_phase4_without_fault_setup_reports_not_applicable(monkeypatch):
    """When fault_setup is NOT_RUN, shadow verification must report NOT_APPLICABLE, never PASSED."""
    monkeypatch.delenv("DEBATE_MOCK_LLM", raising=False)
    shadow_dir = REPO_ROOT / "Arse_shadow"
    import sys
    if str(shadow_dir) not in sys.path:
        sys.path.insert(0, str(shadow_dir))
    from shadow_sandbox.run_pipeline import run_phase4_pipeline

    stages = []
    from run_mvp_pipeline import build_action_proposed
    envelope = build_action_proposed("case_11", {
        "status": "COMPLETED",
        "phase3_status": "COMPLETED",
        "confidence_score": 92.0,
        "execution_tier": "TIER_1_AUTONOMOUS_EXECUTION",
        "safety_violation": False,
        "solution": {
            "primary_component": "postgres-db",
            "confidence": 0.92,
            "evidence_refs": ["FATAL [postgres-db]"],
            "root_cause": "PostgreSQL connection pool exhaustion",
            "intent": {
                "intent_type": "postgres.setting.update",
                "mode": "MUTATE_REVERSIBLE",
                "target_ref": {"kind": "database", "canonical_name": "postgres-db"},
                "parameters": {"setting_name": "max_connections", "value": "200"},
            },
        },
    })

    fake_exec = MagicMock()
    fake_exec.execute.return_value = {"success": True, "output": "SUCCESS: 100"}
    fake_verifier = MagicMock()
    fake_verifier.verify.return_value = {"passed": True}
    with patch("shadow_sandbox.attestation.attest_shadow_environment", return_value=(True, "ATTESTED", "ok")), \
         patch("shadow_sandbox.run_pipeline.get_executor", return_value=fake_exec), \
         patch("shadow_sandbox.run_pipeline.get_verifier", return_value=fake_verifier):
        res = run_phase4_pipeline(envelope, fault_spec=None, on_event=lambda t, d: stages.append((t, d)))

    assert res["status"] == "VERIFICATION_NOT_APPLICABLE"
    assert res["verification"]["status"] == "NOT_APPLICABLE"
    assert res["verification"]["passed"] is False
    ver_stages = [d for t, d in stages if d.get("stage") == "verification"]
    assert ver_stages and ver_stages[0]["status"] == "NOT_APPLICABLE"
