from __future__ import annotations

import json
import tarfile
import time
from datetime import datetime
from pathlib import Path

import httpx

from agentb_blackbox import BlackBoxConfig, RunState
from finalize import finalize_run
from observability import TRACE_TIMEZONE, collect_trace_evidence


def _config(tmp_path: Path) -> BlackBoxConfig:
    return BlackBoxConfig(
        base_url="http://agentb.test/api",
        user_id="1",
        tenant_id="1",
        run_id="unit-run",
        results_dir=tmp_path / "results",
        request_timeout=5,
        stream_timeout=10,
        require_mcp=False,
        require_traces=True,
        require_rag_results=True,
        trace_root=tmp_path / "trace-root",
        max_inline_bytes=1024,
    )


def test_run_state_writes_detailed_actions_and_requests(tmp_path: Path):
    state = RunState(_config(tmp_path))
    case_dir = state.case_dir("tests/test_sample.py::test_case")
    state.trace_marker(case_dir)
    state.record_action(
        case_dir,
        "test.action",
        {"password": "must-not-leak", "nested": {"token": "must-not-leak"}},
    )

    request = httpx.Request(
        "POST",
        "http://agentb.test/api/example",
        headers={"X-Blackbox-Run-ID": "unit-run"},
    )
    response = httpx.Response(
        200,
        request=request,
        headers={"Content-Type": "application/json", "X-AgentB-Instance-ID": "agentb-1"},
        json={"ok": True},
    )
    state.record_request(
        case_dir,
        action_id="action-1",
        started_at="2026-12-08T00:00:00+08:00",
        elapsed_ms=12,
        method="POST",
        path="/example",
        request_headers={"Authorization": "Bearer secret", "X-User-ID": "1"},
        request_body={"json": {"prompt": "hello", "api_key": "secret"}},
        response=response,
        response_headers=dict(response.headers),
        response_body_log={"ok": True},
    )

    actions = [
        json.loads(line)
        for line in (case_dir / "actions.ndjson").read_text(encoding="utf-8").splitlines()
    ]
    requests = [
        json.loads(line)
        for line in (case_dir / "requests.ndjson").read_text(encoding="utf-8").splitlines()
    ]
    assert any(action["event"] == "test.action" for action in actions)
    assert requests[0]["elapsed_ms"] == 12
    assert requests[0]["request_headers"]["Authorization"] == "[REDACTED]"
    assert requests[0]["request_body"]["json"]["api_key"] == "[REDACTED]"
    assert "must-not-leak" not in (state.run_dir / "runner.log").read_text(encoding="utf-8")


def test_trace_collection_extracts_case_marker(tmp_path: Path):
    state = RunState(_config(tmp_path))
    case_dir = state.case_dir("tests/test_sample.py::test_trace")
    marker = state.trace_marker(case_dir)
    trace_root = state.config.trace_root
    day = datetime.now(TRACE_TIMEZONE).date().isoformat()
    trace_file = trace_root / day / "agentb-1__part-001__start-test__active.log"
    trace_file.parent.mkdir(parents=True)
    trace_file.write_text(
        "\n".join(
            [
                "=== DIRECTOR LLM REQUEST START ===",
                "system prompt",
                marker,
                "user prompt",
                '{"type":"tool_calls"}',
                "=== DIRECTOR LLM REQUEST END ===",
            ]
        ),
        encoding="utf-8",
    )

    result = collect_trace_evidence(
        run_dir=state.run_dir,
        trace_root=trace_root,
        run_id=state.config.run_id,
        case_markers=state._trace_markers,
        started_epoch=time.time() - 5,
    )

    assert result["status"] == "captured"
    index = json.loads(
        (state.run_dir / "llm_decision_trace" / "index.json").read_text(encoding="utf-8")
    )
    assert index["cases"][0]["status"] == "captured"
    matched = list((state.run_dir / "llm_decision_trace" / "matched").glob("*.log"))
    assert matched and marker in matched[0].read_text(encoding="utf-8")


def test_missing_required_trace_fails_gate(tmp_path: Path):
    state = RunState(_config(tmp_path))
    case_dir = state.case_dir("tests/test_sample.py::test_missing_trace")
    state.trace_marker(case_dir)
    state.record_report(
        type("Item", (), {"nodeid": "tests/test_sample.py::test_missing_trace"})(),
        type(
            "Report",
            (),
            {"when": "call", "outcome": "passed", "duration": 0.1, "longrepr": None},
        )(),
    )

    state.finish()

    summary = json.loads((state.run_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["trace_capture"]["status"] == "unavailable"
    assert summary["gate"]["status"] == "failed"


def test_finalize_archives_run_and_checksum(tmp_path: Path):
    run_dir = tmp_path / "results" / "unit-run"
    run_dir.mkdir(parents=True)
    (run_dir / "case.log").write_text("case log\n", encoding="utf-8")
    (run_dir / "summary.json").write_text(
        json.dumps(
            {
                "run_id": "unit-run",
                "gate": {"status": "passed", "reasons": []},
                "trace_capture": {"status": "captured", "cases": []},
            }
        ),
        encoding="utf-8",
    )

    archive = finalize_run(
        run_dir=run_dir,
        archive_dir=run_dir.parent,
        pytest_exit_code=0,
    )

    assert archive.exists()
    checksum = archive.with_name(f"{archive.name}.sha256")
    assert checksum.exists()
    with tarfile.open(archive, "r:gz") as package:
        names = package.getnames()
    assert "unit-run/summary.json" in names
    assert "unit-run/artifact_manifest.json" in names
    assert "unit-run/sha256sums.txt" in names
