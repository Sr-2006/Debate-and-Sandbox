#!/usr/bin/env python3
"""
shadow_sandbox/run_pipeline.py

Simplified 7-Step Phase 4 Shadow Sandbox Pipeline Orchestrator:
1. RECEIVED
2. VALIDATED
3. OBSERVED_BEFORE
4. EXECUTED_OR_BLOCKED
5. OBSERVED_AFTER
6. VERIFIED_OR_ROLLED_BACK
7. REPORTED
"""

import os
import sys
import time
import json
import glob
import argparse
from typing import Dict, Any, Optional

from contracts.canonical_json import compute_payload_hash
from contracts.reason_codes import ReasonCode, TerminalState
from contracts.validation import validate_envelope, get_capabilities, is_mvp_supported
from shadow_sandbox.persistence import SandboxPersistence
from shadow_sandbox.state_machine import ExecutionStateMachine
from shadow_sandbox.remediation.executors.docker_executor import DockerExecutor, MockDockerExecutor
from shadow_sandbox.remediation.executors.postgres_executor import PostgresExecutor, MockPostgresExecutor
from shadow_sandbox.remediation.executors.redis_executor import RedisExecutor, MockRedisExecutor
from shadow_sandbox.remediation.verifiers.service_health import ServiceHealthVerifier, MockVerifier

from shadow_sandbox.remediation.verifiers.postgres_verifier import PostgresVerifier
from shadow_sandbox.remediation.verifiers.redis_verifier import RedisVerifier
from shadow_sandbox.faults.fault_agent import FaultSelectionAgent
from shadow_sandbox.faults.fault_injector import recover_all, log_fault_event


def get_executor(executor_name: str, is_simulated: bool = False):
    if is_simulated:
        if executor_name == "postgres_executor":
            return MockPostgresExecutor()
        elif executor_name == "redis_executor":
            return MockRedisExecutor()
        else:
            return MockDockerExecutor()
    if executor_name == "postgres_executor":
        return PostgresExecutor()
    elif executor_name == "redis_executor":
        return RedisExecutor()
    else:
        return DockerExecutor()


def get_verifier(verifier_name: str, is_simulated: bool = False):
    if is_simulated:
        return MockVerifier()
    if verifier_name == "postgres_verifier":
        return PostgresVerifier()
    elif verifier_name == "redis_verifier":
        return RedisVerifier()
    else:
        return ServiceHealthVerifier()


def check_attestation(
    target_name: str,
    target_kind: str = "container",
    target_ref: Optional[Dict[str, Any]] = None,
    blocked: bool = False,
    is_simulated: bool = False
) -> Dict[str, Any]:
    if blocked or not target_name or target_name in ["None", "unknown", "unknown-service", "shadow-None", "shadow-unknown-service", ""]:
        return {
            "attempted": False,
            "attested": False,
            "reason": "Execution blocked before target attestation"
        }

    canonical = (target_ref.get("canonical_name") if target_ref else None) or target_name
    shadow_target = canonical if canonical.startswith("shadow-") else f"shadow-{canonical}"

    if is_simulated:
        return {
            "attempted": True,
            "attested": True,
            "simulated": True,
            "target": shadow_target,
            "container_id": "c1234567890a",
            "status": "running"
        }

    from shadow_sandbox.attestation import attest_shadow_environment

    passed, reason_code, reason_msg = attest_shadow_environment(
        target_name=canonical,
        target_kind=target_kind,
        target_ref=target_ref
    )

    reason_str = reason_code.value if hasattr(reason_code, "value") else str(reason_code)

    if passed:
        return {
            "attempted": True,
            "attested": True,
            "target": shadow_target,
            "status": "running",
            "reason_code": reason_str,
            "reason": reason_msg
        }
    else:
        return {
            "attempted": True,
            "attested": False,
            "target": shadow_target,
            "reason_code": reason_str,
            "reason": reason_msg
        }


def run_phase4_pipeline(
    v2_envelope: Dict[str, Any],
    fault_spec: Optional[Dict[str, Any]] = None,
    is_simulated: bool = False,
    on_event: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Executes Phase 4 shadow sandbox in 7 explicit steps and returns structured phase_4 context block.
    """
    start_time = time.perf_counter()

    def _emit_stage(
        stage: str,
        status: str,
        reason_code: str = "",
        duration_ms: float = 0.0,
        attempted: bool = True,
    ) -> None:
        if on_event is None:
            return
        try:
            on_event(
                "phase4_stage",
                {
                    "stage": stage,
                    "status": status,
                    "reason_code": reason_code or status,
                    "duration_ms": float(duration_ms),
                    "attempted": bool(attempted),
                },
            )
        except Exception:
            pass
    simulated_flag = is_simulated or bool(v2_envelope.get("simulated")) or bool(os.environ.get("DEBATE_MOCK_LLM") == "1")

    incident_id = v2_envelope.get("incident_id", "case_unknown")
    payload_hash = v2_envelope.get("payload_hash") or compute_payload_hash(v2_envelope)

    sm = ExecutionStateMachine(incident_id, payload_hash)

    # 1. Step 1: RECEIVED (Recorded on ExecutionStateMachine initialization)

    # 2. Step 2: VALIDATED
    is_valid, errs, val_reason = validate_envelope(v2_envelope)
    if not is_valid:
        sm.transition_to("VALIDATION_FAILED", val_reason, "; ".join(errs))
        duration_ms = int((time.perf_counter() - start_time) * 1000)
        return {
            "status": "VALIDATION_FAILED",
            "exact_input": v2_envelope,
            "target": v2_envelope.get("target_ref", {}),
            "attestation": {"attempted": False, "attested": False, "reason": "Execution blocked before target attestation"},
            "before_observations": {},
            "fault_setup": {"injected": False},
            "execution": {"capability": "unknown", "parameters": {}, "result": {}, "duration_ms": 0},
            "after_observations": {},
            "verification": {"passed": False},
            "rollback": {"attempted": False, "result": None},
            "cleanup": {"completed": True},
            "state_history": sm.get_summary()["history"],
            "duration_ms": duration_ms
        }

    sm.transition_to("VALIDATED", ReasonCode.DIAGNOSED, "Validated v2 envelope schema and catalog entry")

    intents = v2_envelope.get("intents", [])
    first_intent = intents[0] if intents else {}
    intent_type = first_intent.get("intent_type", "NO_SUPPORTED_ACTION")
    mode = first_intent.get("mode", "OBSERVE")
    target_ref = first_intent.get("target_ref") or v2_envelope.get("target_ref") or {}
    canonical_target = target_ref.get("canonical_name")
    shadow_target = (
        canonical_target
        if canonical_target and canonical_target.startswith("shadow-")
        else f"shadow-{canonical_target}"
        if canonical_target
        else None
    )
    parameters = first_intent.get("parameters", {})
    requires_human_approval = bool(first_intent.get("requires_human_approval", False) or v2_envelope.get("safety_violation", False))

    capabilities = get_capabilities()
    mapping_valid = intent_type in capabilities and intent_type != "NO_SUPPORTED_ACTION"
    cap_meta = capabilities.get(intent_type, {})
    is_supported = is_mvp_supported(intent_type)

    diag_conf = v2_envelope.get("phase3_confidence", {}).get("score", 0.0)

    # 1. Block safety violation / high-risk / human-approval action (MUST precede capability checks and low confidence branch)
    if mode == "MUTATE_HIGH_RISK" or requires_human_approval:
        sm.transition_to("BLOCKED_SAFETY_VIOLATION", ReasonCode.BLOCKED_SAFETY, f"High risk action {intent_type} requires human approval")

        duration_ms = int((time.perf_counter() - start_time) * 1000)
        return {
            "status": "HUMAN_REVIEW_REQUIRED",
            "exact_input": v2_envelope,
            "target": target_ref,
            "attestation": {"attempted": False, "attested": False, "reason": "Execution blocked before target attestation"},
            "before_observations": {},
            "fault_setup": {"injected": False},
            "execution": {"attempted": False, "capability": intent_type, "parameters": parameters, "result": {"success": False, "reason": "High risk action requires human review"}, "duration_ms": 0},
            "after_observations": {},
            "verification": {"passed": False},
            "rollback": {"attempted": False, "result": None},
            "cleanup": {"completed": True},
            "state_history": sm.get_summary()["history"],
            "duration_ms": duration_ms
        }

    # 2. Reject unknown/unmapped capability
    if intent_type == "NO_SUPPORTED_ACTION" or not mapping_valid:
        sm.transition_to("BLOCKED_UNKNOWN_CAPABILITY", ReasonCode.BLOCKED_UNKNOWN_CAPABILITY, f"Unmapped intent '{intent_type}'")
        duration_ms = int((time.perf_counter() - start_time) * 1000)
        return {
            "status": "NO_SUPPORTED_ACTION",
            "exact_input": v2_envelope,
            "target": target_ref,
            "attestation": {"attempted": False, "attested": False, "reason": "Execution blocked before target attestation"},
            "before_observations": {},
            "fault_setup": {"injected": False},
            "execution": {"attempted": False, "capability": intent_type, "parameters": parameters, "result": {"success": False, "reason": "No supported action"}, "duration_ms": 0},
            "after_observations": {},
            "verification": {"passed": False},
            "rollback": {"attempted": False, "result": None},
            "cleanup": {"completed": True},
            "state_history": sm.get_summary()["history"],
            "duration_ms": duration_ms
        }

    # 3. Reject unsupported MVP capability
    if not is_supported:
        sm.transition_to("UNSUPPORTED_IN_MVP", ReasonCode.BLOCKED_UNKNOWN_CAPABILITY, f"Capability '{intent_type}' is not supported in MVP")
        duration_ms = int((time.perf_counter() - start_time) * 1000)
        return {
            "status": "UNSUPPORTED_IN_MVP",
            "exact_input": v2_envelope,
            "target": target_ref,
            "attestation": {"attempted": False, "attested": False, "reason": "Execution blocked before target attestation"},
            "before_observations": {},
            "fault_setup": {"injected": False},
            "execution": {
                "attempted": False,
                "capability": intent_type,
                "parameters": parameters,
                "result": {"success": False, "reason": f"Capability '{intent_type}' has mvp_supported: false. Implementation deferred."},
                "duration_ms": 0
            },
            "after_observations": {},
            "verification": {"passed": False, "detail": "Unsupported executor in MVP"},
            "rollback": {"attempted": False, "result": None},
            "cleanup": {"completed": True},
            "state_history": sm.get_summary()["history"],
            "duration_ms": duration_ms
        }

    # 4. Handle low-confidence observation (Attest target BEFORE calling observation executor)
    if diag_conf is not None and diag_conf < 0.50:
        obs_target = shadow_target or "shadow-container"
        target_kind_name = target_ref.get("kind", "container") if target_ref else "container"
        obs_attestation = check_attestation(obs_target, target_kind=target_kind_name, target_ref=target_ref, blocked=False, is_simulated=simulated_flag)

        if not obs_attestation.get("attested"):
            sm.transition_to("ATTESTATION_FAILED", ReasonCode.ATTESTATION_FAILED, f"Target attestation failed for {obs_target}")
            duration_ms = int((time.perf_counter() - start_time) * 1000)
            return {
                "status": "ATTESTATION_FAILED",
                "exact_input": v2_envelope,
                "target": target_ref,
                "attestation": obs_attestation,
                "before_observations": {},
                "fault_setup": {"injected": False},
                "execution": {"attempted": False, "capability": "observe.logs.search", "parameters": {"max_lines": 50}, "result": {"success": False, "reason": "Attestation failed"}, "duration_ms": 0},
                "after_observations": {},
                "verification": {"passed": False},
                "rollback": {"attempted": False, "result": None},
                "cleanup": {"completed": True},
                "state_history": sm.get_summary()["history"],
                "duration_ms": duration_ms
            }

        sm.transition_to("OBSERVED_BEFORE", ReasonCode.DIAGNOSED, "Running read-only observation for low confidence case")
        doc_exec = get_executor("docker_executor", is_simulated=simulated_flag)
        obs_res = doc_exec.execute(obs_target, "observe.logs.search", {"max_lines": 50})
        sm.transition_to("REPORTED", ReasonCode.DIAGNOSED, "Read-only observation complete")
        duration_ms = int((time.perf_counter() - start_time) * 1000)
        return {
            "status": "READ_ONLY_OBSERVED",
            "exact_input": v2_envelope,
            "target": target_ref,
            "attestation": obs_attestation,
            "before_observations": {"obs": obs_res},
            "fault_setup": {"injected": False},
            "execution": {"attempted": True, "capability": "observe.logs.search", "parameters": {"max_lines": 50}, "result": obs_res, "duration_ms": 0},
            "after_observations": {"obs": obs_res},
            "verification": {"passed": bool(obs_res.get("success", False))},
            "rollback": {"attempted": False, "result": None},
            "cleanup": {"completed": True},
            "state_history": sm.get_summary()["history"],
            "duration_ms": duration_ms
        }

    # Perform real target attestation check
    target_kind_name = target_ref.get("kind", "container") if target_ref else "container"
    if str(intent_type).startswith("container.") and target_kind_name == "service":
        target_kind_name = "container"
    attestation = check_attestation(shadow_target, target_kind=target_kind_name, target_ref=target_ref, blocked=False, is_simulated=simulated_flag)
    _emit_stage(
        "attestation",
        "ATTESTED" if attestation.get("attested") else "FAILED",
        "ATTESTED" if attestation.get("attested") else "ATTESTATION_FAILED",
        attempted=bool(attestation.get("attempted", True)),
    )
    if not attestation.get("attested"):
        sm.transition_to("ATTESTATION_FAILED", ReasonCode.ATTESTATION_FAILED, f"Target attestation failed for {shadow_target}")
        duration_ms = int((time.perf_counter() - start_time) * 1000)
        return {
            "status": "ATTESTATION_FAILED",
            "exact_input": v2_envelope,
            "target": target_ref,
            "attestation": attestation,
            "before_observations": {},
            "fault_setup": {"injected": False},
            "execution": {"attempted": False, "capability": intent_type, "parameters": parameters, "result": {"success": False, "reason": "Attestation failed"}, "duration_ms": 0},
            "after_observations": {},
            "verification": {"passed": False},
            "rollback": {"attempted": False, "result": None},
            "cleanup": {"completed": True},
            "state_history": sm.get_summary()["history"],
            "duration_ms": duration_ms
        }

    # 3. Step 3: OBSERVED_BEFORE
    sm.transition_to("OBSERVED_BEFORE", ReasonCode.DIAGNOSED, "Capturing target pre-state before mutation")
    executor_name = cap_meta.get("executor", "docker_executor")
    verifier_name = cap_meta.get("verifier", "service_health")
    executor = get_executor(executor_name, is_simulated=simulated_flag)
    verifier = get_verifier(verifier_name, is_simulated=simulated_flag)


    # Optional Fault Injection if fault_spec or injected_chaos_context provided
    fault_info = {"injected": False}
    raw_fault = fault_spec or v2_envelope.get("fault_spec") or v2_envelope.get("injected_chaos_context")
    if raw_fault and isinstance(raw_fault, dict):
        chaos_name = str(
            raw_fault.get("fault_type")
            or raw_fault.get("chaos_fault_name")
            or raw_fault.get("fault_name")
            or ""
        ).strip().lower()
        if not chaos_name and isinstance(raw_fault.get("active_infrastructure_mutations"), str):
            mut_text = raw_fault["active_infrastructure_mutations"].lower()
            for candidate in (
                "pause_container",
                "http_exhaust_pool",
                "network_latency",
                "http_slow",
                "cpu_throttle",
                "memory_limit",
                "rabbitmq_backlog",
                "postgres_connection_pressure",
                "kill_container",
                "restart_container",
            ):
                if candidate in mut_text:
                    chaos_name = candidate
                    break
        f_params = dict(raw_fault.get("parameters") or raw_fault.get("params") or {})
        primitive = None
        if chaos_name in ("apply_resource_exhaustion", "apply_queue_pressure", "apply_latency", "apply_process_disruption"):
            primitive = chaos_name
        elif chaos_name in ("pause_container", "kill_container", "restart_container"):
            primitive = "apply_process_disruption"
            f_params.setdefault("mode", "pause" if chaos_name == "pause_container" else "restart")
        elif chaos_name in ("network_latency", "http_slow"):
            primitive = "apply_latency"
            f_params.setdefault("delay_ms", int(f_params.get("delayMs", 500)))
        elif chaos_name in ("cpu_throttle", "memory_limit", "postgres_connection_pressure", "http_exhaust_pool"):
            primitive = "apply_resource_exhaustion"
            if chaos_name in ("postgres_connection_pressure", "http_exhaust_pool") and shadow_target == "shadow-postgres-db":
                f_params.setdefault("resource_type", "postgres_connections")
            elif chaos_name == "memory_limit":
                f_params.setdefault("resource_type", "memory_limit")
            elif chaos_name == "cpu_throttle":
                f_params.setdefault("resource_type", "cpu_throttle")
        elif chaos_name == "rabbitmq_backlog":
            primitive = "apply_queue_pressure"

        if primitive:
            fault_agent = FaultSelectionAgent()
            try:
                recover_all(shadow_target)
                before_state = fault_agent.execute_fault_primitive(shadow_target, primitive, f_params)
                log_fault_event(incident_id, primitive, shadow_target, f_params, before_state, active=True)
                fault_info = {"injected": True, "primitive": primitive, "parameters": f_params, "initial_state": before_state}
            except Exception as e:
                fault_info = {"injected": False, "error": str(e)}
    _emit_stage(
        "fault_setup",
        "INJECTED" if fault_info.get("injected") else "NOT_RUN",
        "INJECTED" if fault_info.get("injected") else "NO_FAULT_SPEC",
        attempted=bool(raw_fault and isinstance(raw_fault, dict) and (raw_fault.get("fault_type") or raw_fault.get("chaos_fault_name") or raw_fault.get("fault_name"))),
    )

    # Capture before_observations
    before_obs = {}
    pre_state_val = None
    try:
        if intent_type == "postgres.setting.update":
            s_name = parameters.get("setting_name")
            r = executor.execute(shadow_target, "postgres.setting.read", {"setting_name": s_name})
            before_obs = r
            if r.get("success"):
                pre_state_val = r.get("output", "").replace("SUCCESS: ", "").strip()
        elif intent_type == "redis.eviction_policy.update":
            r = executor.execute(shadow_target, "redis.eviction_policy.read", {})
            before_obs = r
            if r.get("success"):
                pre_state_val = r.get("output", "").replace("SUCCESS: ", "").strip()
        elif intent_type == "container.restart":
            before_obs = executor.inspect_container(shadow_target)
            if before_obs.get("success"):
                pre_state_val = before_obs
        elif intent_type == "observe.logs.search":
            before_obs = executor.execute(shadow_target, "observe.logs.search", parameters)
            pre_state_val = before_obs
    except Exception as e:
        before_obs = {"error": str(e)}
    _emit_stage(
        "before_observations",
        "CAPTURED" if pre_state_val is not None else "FAILED",
        "CAPTURED" if pre_state_val is not None else "PRECONDITION_FAILED",
        attempted=True,
    )

    # If before-state cannot be read for mutating capability, do NOT mutate!
    if mode != "OBSERVE" and pre_state_val is None:
        sm.transition_to("PRECONDITION_FAILED", ReasonCode.PRECONDITION_FAILED, f"Unable to read genuine pre-state for {intent_type}; mutation aborted")
        duration_ms = int((time.perf_counter() - start_time) * 1000)
        return {
            "status": "PRECONDITION_FAILED",
            "exact_input": v2_envelope,
            "target": target_ref,
            "attestation": attestation,
            "before_observations": before_obs,
            "fault_setup": fault_info,
            "execution": {"attempted": False, "capability": intent_type, "parameters": parameters, "result": {"success": False, "reason": "Pre-state read failed"}, "duration_ms": 0},
            "after_observations": {},
            "verification": {"passed": False},
            "rollback": {"attempted": False, "result": None},
            "cleanup": {"completed": True},
            "state_history": sm.get_summary()["history"],
            "duration_ms": duration_ms
        }

    # 4. Step 4: EXECUTED_OR_BLOCKED
    sm.transition_to("EXECUTED_OR_BLOCKED", ReasonCode.DIAGNOSED, f"Executing {intent_type}")
    exec_start = time.perf_counter()
    exec_res = executor.execute(shadow_target, intent_type, parameters)
    exec_duration_ms = int((time.perf_counter() - exec_start) * 1000)
    _emit_stage(
        "execution",
        "SUCCESS" if exec_res.get("success") else "FAILED",
        "EXECUTED" if exec_res.get("success") else "EXECUTION_FAILED",
        duration_ms=exec_duration_ms,
        attempted=True,
    )

    # 5. Step 5: OBSERVED_AFTER
    sm.transition_to("OBSERVED_AFTER", ReasonCode.DIAGNOSED, "Capturing target post-state")
    after_obs = {}
    try:
        if intent_type == "postgres.setting.update":
            s_name = parameters.get("setting_name")
            after_obs = executor.execute(shadow_target, "postgres.setting.read", {"setting_name": s_name})
        elif intent_type == "redis.eviction_policy.update":
            after_obs = executor.execute(shadow_target, "redis.eviction_policy.read", {})
        elif intent_type == "container.restart":
            after_obs = executor.inspect_container(shadow_target)
        elif intent_type == "observe.logs.search":
            after_obs = exec_res
    except Exception as e:
        after_obs = {"error": str(e)}

    if isinstance(before_obs, dict):
        before_obs["attempted"] = True
    if isinstance(after_obs, dict):
        after_obs["attempted"] = True
    _emit_stage(
        "after_observations",
        "CAPTURED" if not after_obs.get("error") else "FAILED",
        "CAPTURED" if not after_obs.get("error") else "OBSERVATION_FAILED",
        attempted=True,
    )

    # 6. Step 6: VERIFIED_OR_ROLLED_BACK
    sm.transition_to("VERIFIED_OR_ROLLED_BACK", ReasonCode.DIAGNOSED, "Verifying postconditions and executing rollback if needed")
    ver_res = verifier.verify(shadow_target, intent_type, parameters, exec_res)
    if isinstance(ver_res, dict):
        ver_res["attempted"] = True
    raw_passed = bool(ver_res.get("passed", False))

    if raw_passed and not simulated_flag and mode != "OBSERVE" and not fault_info.get("injected"):
        ver_res = {
            "passed": False,
            "status": "NOT_APPLICABLE",
            "reason_code": "NO_FAULT_INJECTED",
            "reason": "fault_setup was not executed; shadow verification is NOT_APPLICABLE",
            "attempted": False,
        }
        _emit_stage(
            "verification",
            "NOT_APPLICABLE",
            "NO_FAULT_INJECTED",
            attempted=False,
        )
        rollback_info = {
            "attempted": False,
            "status": "NOT_REQUIRED",
            "reason_code": "NO_FAULT_INJECTED",
            "reason": "No fault injected; rollback not required",
            "result": None,
        }
        final_status = "VERIFICATION_NOT_APPLICABLE"
        passed = False
    else:
        passed = raw_passed
        _emit_stage(
            "verification",
            "PASSED" if passed else "FAILED",
            "VERIFIED" if passed else "VERIFICATION_FAILED",
            attempted=True,
        )

        rollback_info = {"attempted": False, "result": None}
        final_status = "SIMULATION_VERIFIED" if simulated_flag else "SANDBOX_VERIFIED"

    if raw_passed and not simulated_flag and mode != "OBSERVE" and not fault_info.get("injected"):
        pass
    elif passed:
        final_status = "SIMULATION_VERIFIED" if simulated_flag else "SANDBOX_VERIFIED"
        rollback_info = {
            "attempted": False,
            "status": "NOT_REQUIRED",
            "reason_code": "NOT_REQUIRED",
            "reason": "Verification passed; rollback not required",
            "result": None
        }
    else:
        if not exec_res.get("success", False):
            # Execution failed before mutation completed - no rollback required
            rollback_info = {
                "attempted": False,
                "status": "NOT_REQUIRED",
                "reason_code": "NOT_REQUIRED",
                "reason": "Execution failed before state change; rollback not required",
                "result": None
            }
            final_status = "SANDBOX_EXECUTION_FAILED" if not simulated_flag else "SIMULATION_EXECUTION_FAILED"
        else:
            # Execution succeeded but verification failed -> perform rollback to captured pre-state
            rollback_info["attempted"] = True
            rb_exec = {}
            try:
                if intent_type == "postgres.setting.update" and isinstance(pre_state_val, str):
                    s_name = parameters.get("setting_name")
                    rb_exec = executor.execute(shadow_target, intent_type, {"setting_name": s_name, "value": pre_state_val})
                elif intent_type == "redis.eviction_policy.update" and isinstance(pre_state_val, str):
                    rb_exec = executor.execute(shadow_target, intent_type, {"policy": pre_state_val})
                elif intent_type == "container.restart":
                    rb_exec = executor.execute(shadow_target, "container.restart", {})
                else:
                    rb_exec = {"success": False, "reason": "No captured pre-state value available for rollback"}
            except Exception as e:
                rb_exec = {"success": False, "error": str(e)}

            rollback_info["result"] = rb_exec

            # Re-read post-rollback state and verify restoration against captured pre-state
            post_rb_obs = {}
            restored = False
            try:
                if intent_type == "postgres.setting.update" and isinstance(pre_state_val, str):
                    s_name = parameters.get("setting_name")
                    post_rb_obs = executor.execute(shadow_target, "postgres.setting.read", {"setting_name": s_name})
                    val = post_rb_obs.get("output", "").replace("SUCCESS: ", "").strip()
                    restored = (val == pre_state_val)
                elif intent_type == "redis.eviction_policy.update" and isinstance(pre_state_val, str):
                    post_rb_obs = executor.execute(shadow_target, "redis.eviction_policy.read", {})
                    val = post_rb_obs.get("output", "").replace("SUCCESS: ", "").strip()
                    restored = (val == pre_state_val)
                elif intent_type == "container.restart":
                    post_rb_obs = executor.inspect_container(shadow_target)
                    restored = rb_exec.get("success", False) and post_rb_obs.get("success", False)
            except Exception:
                restored = False

            if rb_exec.get("success") and restored:
                final_status = "SANDBOX_FAILED_ROLLED_BACK"
            else:
                final_status = "SANDBOX_FAILED_ROLLBACK_FAILED"

    # 7. Step 7: REPORTED
    if final_status in ["SANDBOX_VERIFIED", "SIMULATION_VERIFIED"]:
        reported_reason = ReasonCode.VERIFIED_RECOVERED
    elif final_status in ["SANDBOX_EXECUTION_FAILED", "SIMULATION_EXECUTION_FAILED"]:
        reported_reason = ReasonCode.EXECUTION_FAILED
    elif final_status == "SANDBOX_FAILED_ROLLED_BACK":
        reported_reason = ReasonCode.VERIFICATION_FAILED_ROLLED_BACK
    else:
        reported_reason = ReasonCode.VERIFICATION_FAILED_ROLLBACK_FAILED
    sm.transition_to("REPORTED", reported_reason, f"Phase 4 completed with status {final_status}")
    _emit_stage(
        "rollback",
        rollback_info.get("status", "COMPLETED" if rollback_info.get("attempted") else "NOT_REQUIRED"),
        rollback_info.get("reason_code", "ROLLED_BACK" if rollback_info.get("attempted") else "NOT_REQUIRED"),
        attempted=bool(rollback_info.get("attempted", False)),
    )


    # Cleanup fault if injected
    if fault_info.get("injected"):
        try:
            recover_all(shadow_target)
        except Exception:
            pass
    _emit_stage("cleanup", "COMPLETED", "CLEANED_UP", attempted=True)

    duration_ms = int((time.perf_counter() - start_time) * 1000)

    return {
        "status": final_status,
        "exact_input": v2_envelope,
        "target": target_ref,
        "attestation": attestation,
        "before_observations": before_obs,
        "fault_setup": fault_info,
        "execution": {
            "attempted": True,
            "capability": intent_type,
            "parameters": parameters,
            "result": exec_res,
            "duration_ms": exec_duration_ms
        },
        "after_observations": after_obs,
        "verification": ver_res,
        "rollback": rollback_info,
        "cleanup": {"completed": True},
        "state_history": sm.get_summary()["history"],
        "duration_ms": duration_ms
    }



def process_incident(incident_file: str, settle_wait_s: float = 1.0) -> Optional[str]:
    """Legacy incident runner."""
    if not os.path.exists(incident_file):
        return None
    with open(incident_file, "r", encoding="utf-8") as f:
        data = json.load(f)

    v2_env = data.get("raw_v2_envelope") or data
    res = run_phase4_pipeline(v2_env, fault_spec=data.get("fault_spec"))
    return res.get("status")