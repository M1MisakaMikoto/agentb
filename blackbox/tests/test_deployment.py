from __future__ import annotations

import pytest

from agentb_blackbox import assert_clean_stream


@pytest.mark.p0
def test_health_readiness_and_authentication(api, blackbox_config, case_dir, run_state):
    health = api.health()
    assert health, "health response is empty"
    if "status" in health:
        assert str(health["status"]).lower() not in {"error", "failed"}
    if blackbox_config.require_mcp:
        mcp = health.get("mcp") or {}
        assert mcp.get("available") is True, f"MCP unavailable: {mcp}"

    ready = api.ready()
    assert ready.status_code == 200

    unauthorized = api.request(
        "GET",
        "/session/sessions",
        auth=False,
        expected=(401,),
    )
    assert unauthorized.status_code == 401
    run_state.add_resource(case_dir, "health", health)


@pytest.mark.p0
def test_session_affinity_headers(api, case_dir, run_state):
    routed_instances = []
    for index in range(8):
        session_id, _, creation_instance = api.create_session(f"affinity-{index}")
        assert creation_instance, "AgentB did not return X-AgentB-Instance-ID"

        observed = {creation_instance}
        for _ in range(2):
            response = api.request(
                "GET",
                f"/session/sessions/{session_id}",
                affinity=session_id,
            )
            instance_id = response.headers.get("X-AgentB-Instance-ID")
            assert instance_id, "AgentB did not return X-AgentB-Instance-ID"
            observed.add(instance_id)

        assert len(observed) == 1, (
            f"session {session_id} moved between instances: {sorted(observed)}"
        )
        routed_instances.append(next(iter(observed)))

    run_state.add_resource(case_dir, "routed_instances", routed_instances)


@pytest.mark.p0
def test_sse_round_trip(api, case_dir, run_state):
    session_id, _, _ = api.create_session("sse")
    conversation_id = api.create_conversation(
        session_id,
        "这是黑盒连通性测试。不要调用任何工具，只输出：黑盒测试通过。",
    )
    stream = api.stream_conversation(conversation_id, session_id)
    assert_clean_stream(stream)
    assert "黑盒测试通过" in stream.text
    assert "done" in stream.event_types
    run_state.add_resource(case_dir, "sse_terminal", stream.terminal_type)
    run_state.add_resource(case_dir, "sse_event_count", len(stream.events))
