from __future__ import annotations

import hashlib
import html
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlencode

import httpx

from observability import (
    collect_trace_evidence,
    describe_request,
    describe_value,
    epoch_ms,
    new_action_id,
    now,
    redact,
    response_body,
    safe_name,
    sha256_bytes,
    timestamp,
    write_json,
    write_text,
)


TERMINAL_EVENTS = {"done", "error", "cancelled"}
FORBIDDEN_RUNTIME_ERRORS = (
    "GRAPH_RECURSION_LIMIT",
    "Recursion limit of",
    "Arrearage",
    "overdue-payment",
)


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    return str(value)


def _safe_name(value: str, limit: int = 100) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-")
    return (cleaned or "case")[:limit]


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class BlackBoxConfig:
    base_url: str
    user_id: str
    tenant_id: str
    run_id: str
    results_dir: Path
    request_timeout: float
    stream_timeout: float
    require_mcp: bool
    require_traces: bool
    require_rag_results: bool
    trace_root: Path
    max_inline_bytes: int

    @classmethod
    def from_env(cls) -> "BlackBoxConfig":
        base_url = os.getenv("AGENTB_BLACKBOX_BASE_URL", "").strip().rstrip("/")
        user_id = os.getenv("AGENTB_BLACKBOX_USER_ID", "").strip()
        tenant_id = os.getenv("AGENTB_BLACKBOX_TENANT_ID", "").strip()
        if not base_url:
            raise RuntimeError("AGENTB_BLACKBOX_BASE_URL is required")
        if not user_id:
            raise RuntimeError("AGENTB_BLACKBOX_USER_ID is required")
        if not tenant_id:
            raise RuntimeError("AGENTB_BLACKBOX_TENANT_ID is required")
        run_id = os.getenv("AGENTB_BLACKBOX_RUN_ID", "").strip()
        if not run_id:
            stamp = time.strftime("%Y%m%dT%H%M%S")
            run_id = f"{stamp}-{uuid.uuid4().hex[:8]}"
        return cls(
            base_url=base_url,
            user_id=user_id,
            tenant_id=tenant_id,
            run_id=run_id,
            results_dir=Path(os.getenv("AGENTB_BLACKBOX_RESULTS_DIR", "/results")),
            request_timeout=float(os.getenv("AGENTB_BLACKBOX_REQUEST_TIMEOUT", "60")),
            stream_timeout=float(os.getenv("AGENTB_BLACKBOX_STREAM_TIMEOUT", "1200")),
            require_mcp=os.getenv("AGENTB_BLACKBOX_REQUIRE_MCP", "1") == "1",
            require_traces=os.getenv("AGENTB_BLACKBOX_REQUIRE_TRACES", "1") == "1",
            require_rag_results=os.getenv(
                "AGENTB_BLACKBOX_REQUIRE_RAG_RESULTS",
                "1",
            ) == "1",
            trace_root=Path(
                os.getenv(
                    "AGENTB_BLACKBOX_TRACE_ROOT",
                    "/agentb-logs/llm_decision_trace",
                )
            ),
            max_inline_bytes=int(
                os.getenv("AGENTB_BLACKBOX_MAX_INLINE_BYTES", "2000000")
            ),
        )


class RunState:
    def __init__(self, config: BlackBoxConfig):
        self.config = config
        self.run_dir = config.results_dir / config.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.started_at = now()
        self.started_epoch = time.time()
        self._request_counts: dict[str, int] = {}
        self._resources: dict[str, dict[str, Any]] = {}
        self._reports: list[dict[str, Any]] = []
        self._case_started_at: dict[str, str] = {}
        self._trace_markers: dict[str, str] = {}
        self.environment = {
            "run_id": config.run_id,
            "base_url": config.base_url,
            "user_id_sha256": _sha256_text(config.user_id),
            "tenant_id": config.tenant_id,
            "started_at": timestamp(self.started_at),
            "started_epoch": self.started_epoch,
            "keep_data": True,
            "source_commit": os.getenv("AGENTB_BLACKBOX_SOURCE_COMMIT", ""),
            "image": os.getenv("AGENTB_BLACKBOX_IMAGE", ""),
            "trace_root": str(config.trace_root),
            "require_traces": config.require_traces,
            "result_archive": str(config.results_dir / f"{config.run_id}.tar.gz"),
        }
        self._write_json(self.run_dir / "environment.json", self.environment)
        write_text(self.run_dir / "runner.log", "")
        self.record_action(None, "run.started", self.environment)

    def case_dir(self, nodeid: str) -> Path:
        digest = hashlib.sha256(nodeid.encode("utf-8")).hexdigest()[:8]
        path = self.run_dir / "cases" / f"{_safe_name(nodeid)}-{digest}"
        (path / "artifacts").mkdir(parents=True, exist_ok=True)
        key = str(path.relative_to(self.run_dir / "cases"))
        if key not in self._case_started_at:
            started_at = timestamp()
            self._case_started_at[key] = started_at
            self.record_action(path, "case.started", {"started_at": started_at})
        return path

    def case_key(self, case_dir: Path) -> str:
        return str(case_dir.relative_to(self.run_dir / "cases"))

    def trace_marker(self, case_dir: Path) -> str:
        case_key = self.case_key(case_dir)
        marker = (
            f"[AGENTB_BLACKBOX_TRACE run_id={self.config.run_id} "
            f"case={safe_name(case_key, 180)}]"
        )
        self._trace_markers[case_key] = marker
        return marker

    def record_action(
        self,
        case_dir: Path | None,
        event: str,
        details: dict[str, Any] | None = None,
        *,
        action_id: str | None = None,
    ) -> str:
        action_id = action_id or new_action_id()
        occurred_at = now()
        case_key = self.case_key(case_dir) if case_dir is not None else None
        payload = redact(details or {})
        record = {
            "action_id": action_id,
            "timestamp": timestamp(occurred_at),
            "epoch_ms": epoch_ms(occurred_at),
            "elapsed_ms": int((time.time() - self.started_epoch) * 1000),
            "run_id": self.config.run_id,
            "case": case_key,
            "event": event,
            "details": payload,
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        with (self.run_dir / "actions.ndjson").open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")
        with (self.run_dir / "runner.log").open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")
        if case_dir is not None:
            with (case_dir / "actions.ndjson").open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")
            with (case_dir / "case.log").open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")
        return action_id

    def add_resource(self, case_dir: Path, key: str, value: Any) -> None:
        case_key = self.case_key(case_dir)
        self._resources.setdefault(case_key, {})[key] = value
        self.record_action(
            case_dir,
            "resource.recorded",
            {"key": key, "value": value},
        )

    def record_request(
        self,
        case_dir: Path,
        *,
        action_id: str,
        started_at: str,
        elapsed_ms: int,
        method: str,
        path: str,
        request_headers: dict[str, str],
        request_body: Any,
        response: httpx.Response,
        response_headers: dict[str, str],
        response_body_log: Any,
    ) -> None:
        key = str(case_dir)
        current = self._request_counts.get(key, 0) + 1
        self._request_counts[key] = current
        instance_id = response.headers.get("X-AgentB-Instance-ID")
        record = {
            "action_id": action_id,
            "sequence": current,
            "started_at": started_at,
            "finished_at": timestamp(),
            "elapsed_ms": elapsed_ms,
            "method": method,
            "path": path,
            "request_headers": redact(request_headers),
            "request_body": describe_request(request_body),
            "status": response.status_code,
            "instance_id": instance_id,
            "response_headers": redact(response_headers),
            "response_body": response_body_log,
        }
        with (case_dir / "requests.ndjson").open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=_json_default) + "\n")
        self.record_action(
            case_dir,
            "http.response",
            {
                "sequence": current,
                "method": method,
                "path": path,
                "status": response.status_code,
                "instance_id": instance_id,
                "elapsed_ms": elapsed_ms,
            },
            action_id=action_id,
        )

    def record_stream_event(
        self,
        case_dir: Path,
        raw: str,
        *,
        parsed_event: dict[str, Any] | None = None,
        connection_id: str | None = None,
    ) -> None:
        with (case_dir / "stream.ndjson").open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": timestamp(),
                "epoch_ms": epoch_ms(),
                "connection_id": connection_id,
                "raw": raw,
                "parsed": parsed_event,
            }, ensure_ascii=False) + "\n")

    def record_report(self, item, report) -> None:
        if report.when not in {"call", "setup"}:
            return
        if report.when == "setup" and report.outcome == "passed":
            return
        self._reports.append({
            "nodeid": item.nodeid,
            "when": report.when,
            "outcome": report.outcome,
            "duration_seconds": report.duration,
            "longrepr": str(report.longrepr or ""),
        })
        case_dir = self.case_dir(item.nodeid)
        details = {
            "nodeid": item.nodeid,
            "when": report.when,
            "outcome": report.outcome,
            "duration_seconds": round(report.duration, 3),
        }
        if report.outcome == "failed":
            details["failure"] = str(report.longrepr or "")
        self.record_action(
            case_dir,
            f"test.{report.when}.{report.outcome}",
            details,
        )

    def finish(self) -> None:
        trace_capture = collect_trace_evidence(
            run_dir=self.run_dir,
            trace_root=self.config.trace_root,
            run_id=self.config.run_id,
            case_markers=self._trace_markers,
            started_epoch=self.started_epoch,
        )
        latest: dict[str, dict[str, Any]] = {}
        for report in self._reports:
            latest[report["nodeid"]] = report
        cases = []
        for nodeid, report in sorted(latest.items()):
            cases.append({
                "nodeid": nodeid,
                "outcome": report["outcome"],
                "duration_seconds": round(report["duration_seconds"], 3),
                "failure": report["longrepr"] if report["outcome"] == "failed" else None,
            })
        failed_cases = [case for case in cases if case["outcome"] == "failed"]
        trace_gate_failed = bool(
            self.config.require_traces
            and self._trace_markers
            and trace_capture["status"] not in {"captured", "not_required"}
        )
        gate_reasons: list[str] = []
        if failed_cases:
            gate_reasons.append(f"{len(failed_cases)} test case(s) failed")
        if trace_gate_failed:
            gate_reasons.append(
                f"LLM decision trace capture status is {trace_capture['status']}"
            )
        summary = {
            "run_id": self.config.run_id,
            "started_at": self.environment["started_at"],
            "finished_at": timestamp(),
            "total": len(cases),
            "passed": sum(case["outcome"] == "passed" for case in cases),
            "failed": sum(case["outcome"] == "failed" for case in cases),
            "skipped": sum(case["outcome"] == "skipped" for case in cases),
            "trace_capture": trace_capture,
            "gate": {
                "status": "failed" if gate_reasons else "passed",
                "reasons": gate_reasons,
            },
            "cases": cases,
        }
        manifest = {
            **self.environment,
            "finished_at": summary["finished_at"],
            "resources": self._resources,
            "trace_markers": self._trace_markers,
            "trace_capture": trace_capture,
            "gate": summary["gate"],
            "retention": {
                "keep_data": True,
                "cleanup_performed": False,
            },
            "results": summary,
        }
        self.record_action(
            None,
            "run.finished",
            {
                "summary": summary,
                "trace_capture": trace_capture,
            },
        )
        self._write_json(self.run_dir / "summary.json", summary)
        self._write_json(self.run_dir / "run_manifest.json", manifest)
        self._write_html(self.run_dir / "report.html", manifest)

    @staticmethod
    def _write_json(path: Path, value: Any) -> None:
        write_json(path, value)

    @staticmethod
    def _write_html(path: Path, manifest: dict[str, Any]) -> None:
        rows = "".join(
            "<tr>"
            f"<td>{html.escape(case['nodeid'])}</td>"
            f"<td>{html.escape(case['outcome'])}</td>"
            f"<td>{case['duration_seconds']:.3f}s</td>"
            "</tr>"
            for case in manifest["results"]["cases"]
        )
        trace_rows = "".join(
            "<tr>"
            f"<td>{html.escape(case['case'])}</td>"
            f"<td>{html.escape(case['status'])}</td>"
            f"<td>{len(case['matches'])}</td>"
            "</tr>"
            for case in manifest["trace_capture"]["cases"]
        )
        body = json.dumps(manifest, ensure_ascii=False, indent=2, default=_json_default)
        write_text(
            path,
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<title>AgentB Blackbox Report</title>"
            "<style>body{font-family:sans-serif;margin:2rem;background:#0f172a;color:#e2e8f0}"
            "table{border-collapse:collapse;width:100%}td,th{padding:.5rem;border:1px solid #475569}"
            "pre{overflow:auto;background:#020617;padding:1rem}.pass{color:#86efac}.fail{color:#fca5a5}"
            "</style></head><body>"
            f"<h1>AgentB Blackbox {html.escape(manifest['run_id'])}</h1>"
            f"<p>Passed {manifest['results']['passed']} / Failed {manifest['results']['failed']}</p>"
            f"<p>Gate: <strong class='{html.escape(manifest['gate']['status'])}'>"
            f"{html.escape(manifest['gate']['status'])}</strong></p>"
            f"<p>Trace capture: {html.escape(manifest['trace_capture']['status'])}</p>"
            "<table><thead><tr><th>Case</th><th>Outcome</th><th>Duration</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>"
            "<h2>LLM Decision Trace</h2>"
            "<table><thead><tr><th>Case</th><th>Status</th><th>Matches</th></tr></thead>"
            f"<tbody>{trace_rows}</tbody></table>"
            f"<h2>Manifest</h2><pre>{html.escape(body)}</pre>"
            "</body></html>",
        )


@dataclass
class StreamResult:
    events: list[dict[str, Any]] = field(default_factory=list)
    text: str = ""
    tool_calls: list[str] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    instance_ids: set[str] = field(default_factory=set)
    terminal_type: str | None = None
    terminal_content: str = ""
    last_seq: int = 0

    @property
    def event_types(self) -> list[str]:
        return [str(event.get("type") or "") for event in self.events]

    def successful_tool(self, name: str) -> bool:
        return any(
            result.get("tool_name") == name and result.get("success", False)
            for result in self.tool_results
        )


class AgentBClient:
    def __init__(self, config: BlackBoxConfig, state: RunState, case_dir: Path):
        self.config = config
        self.state = state
        self.case_dir = case_dir
        self._client = httpx.Client(
            timeout=httpx.Timeout(
                connect=min(config.request_timeout, 30),
                read=config.stream_timeout,
                write=180,
                pool=30,
            )
        )

    def close(self) -> None:
        self._client.close()

    def _headers(
        self,
        *,
        auth: bool,
        affinity: str | int | None = None,
        action_id: str | None = None,
    ) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "X-Blackbox-Run-ID": self.config.run_id,
            "X-Blackbox-Case-ID": self.state.case_key(self.case_dir),
        }
        if action_id:
            headers["X-Blackbox-Action-ID"] = action_id
        if auth:
            headers["X-User-ID"] = self.config.user_id
            headers["X-Tenant-ID"] = self.config.tenant_id
        if affinity is not None:
            headers["X-AgentB-Affinity-Key"] = str(affinity)
        return headers

    def request(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        affinity: str | int | None = None,
        expected: Iterable[int] = (200,),
        **kwargs: Any,
    ) -> httpx.Response:
        action_id = self.state.record_action(
            self.case_dir,
            "http.request",
            {
                "method": method,
                "path": path,
                "affinity": affinity,
                "auth": auth,
                "request": describe_request(kwargs),
            },
        )
        request_headers = self._headers(
            auth=auth,
            affinity=affinity,
            action_id=action_id,
        )
        started_at = timestamp()
        started = time.perf_counter()
        try:
            response = self._client.request(
                method,
                f"{self.config.base_url}{path}",
                headers=request_headers,
                **kwargs,
            )
        except Exception as exc:
            self.state.record_action(
                self.case_dir,
                "http.exception",
                {
                    "method": method,
                    "path": path,
                    "exception_type": type(exc).__name__,
                    "exception": str(exc),
                    "elapsed_ms": int((time.perf_counter() - started) * 1000),
                },
                action_id=action_id,
            )
            raise
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        try:
            body = response.json()
        except ValueError:
            body = None
        visible_body, artifact = response_body(
            body=body,
            raw_content=response.content,
            content_type=response.headers.get("Content-Type", ""),
            artifact_dir=self.case_dir / "artifacts",
            sequence=self.state._request_counts.get(str(self.case_dir), 0) + 1,
            max_inline_bytes=self.config.max_inline_bytes,
        )
        self.state.record_request(
            self.case_dir,
            action_id=action_id,
            started_at=started_at,
            elapsed_ms=elapsed_ms,
            method=method,
            path=path,
            request_headers=request_headers,
            request_body=kwargs,
            response=response,
            response_headers=dict(response.headers),
            response_body_log=visible_body,
        )
        if artifact is not None:
            self.state.record_action(
                self.case_dir,
                "artifact.saved",
                {
                    "artifact": str(artifact.relative_to(self.case_dir)),
                    "size": artifact.stat().st_size,
                    "sha256": sha256_bytes(artifact.read_bytes()),
                },
            )
        assert response.status_code in set(expected), (
            f"{method} {path}: expected {tuple(expected)}, got {response.status_code}: {body}"
        )
        return response

    @staticmethod
    def data(response: httpx.Response) -> Any:
        body = response.json()
        if not isinstance(body, dict):
            raise AssertionError(f"Expected JSON envelope, got {body!r}")
        if body.get("code") not in (None, 200):
            raise AssertionError(f"API envelope failed: {body}")
        return body.get("data", body)

    def health(self) -> dict[str, Any]:
        response = self.request("GET", "/health", auth=False)
        return response.json()

    def ready(self) -> httpx.Response:
        return self.request("GET", "/health/ready", auth=False)

    def create_session(self, case_id: str) -> tuple[int, str, str | None]:
        title = f"blackbox-{self.config.run_id}-{case_id}"
        provisional = str(uuid.uuid4())
        self.state.record_action(
            self.case_dir,
            "session.create.started",
            {
                "case_id": case_id,
                "title": title,
                "provisional_affinity": provisional,
            },
        )
        response = self.request(
            "POST",
            "/session/sessions",
            affinity=provisional,
            json={"title": title},
        )
        data = self.data(response)
        session_id = int(data["id"])
        workspace_id = str(data["workspace_id"])
        instance_id = response.headers.get("X-AgentB-Instance-ID")
        self.state.add_resource(self.case_dir, "session_id", session_id)
        self.state.add_resource(self.case_dir, "session_title", title)
        self.state.add_resource(self.case_dir, "workspace_id", workspace_id)
        self.state.record_action(
            self.case_dir,
            "session.created",
            {
                "session_id": session_id,
                "workspace_id": workspace_id,
                "instance_id": instance_id,
            },
        )
        return session_id, workspace_id, instance_id

    def create_conversation(
        self,
        session_id: int,
        user_content: str,
        *,
        idempotency_key: str | None = None,
    ) -> str:
        trace_marker = self.state.trace_marker(self.case_dir)
        prompt_with_marker = f"{trace_marker}\n{user_content}"
        self.state.record_action(
            self.case_dir,
            "conversation.create.started",
            {
                "session_id": session_id,
                "trace_marker": trace_marker,
                "idempotency_key": idempotency_key,
                "user_content": prompt_with_marker,
            },
        )
        response = self.request(
            "POST",
            f"/session/sessions/{session_id}/conversations",
            affinity=session_id,
            json={
                "user_content": prompt_with_marker,
                "idempotency_key": idempotency_key or str(uuid.uuid4()),
            },
        )
        conversation_id = str(self.data(response)["conversation_id"])
        self.state.add_resource(self.case_dir, "conversation_id", conversation_id)
        self.state.record_action(
            self.case_dir,
            "conversation.created",
            {
                "session_id": session_id,
                "conversation_id": conversation_id,
                "trace_marker": trace_marker,
            },
        )
        return conversation_id

    def conversation(self, conversation_id: str, session_id: int) -> dict[str, Any]:
        response = self.request(
            "GET",
            f"/session/conversations/{conversation_id}",
            affinity=session_id,
        )
        return self.data(response)

    def stream_conversation(
        self,
        conversation_id: str,
        session_id: int,
        *,
        max_reconnects: int = 2,
    ) -> StreamResult:
        result = StreamResult()
        deadline = time.monotonic() + self.config.stream_timeout
        reconnect = 0
        while time.monotonic() < deadline:
            connection_id = new_action_id()
            query = urlencode({
                "affinity_key": session_id,
                "last_seq": result.last_seq,
                "mode": "interactive",
            })
            path = f"/session/conversations/{conversation_id}/stream?{query}"
            request_headers = self._headers(
                auth=True,
                affinity=session_id,
                action_id=connection_id,
            )
            self.state.record_action(
                self.case_dir,
                "sse.connect.started",
                {
                    "conversation_id": conversation_id,
                    "session_id": session_id,
                    "path": path,
                    "last_seq": result.last_seq,
                    "reconnect": reconnect,
                },
                action_id=connection_id,
            )
            try:
                with self._client.stream(
                    "GET",
                    f"{self.config.base_url}{path}",
                    headers=request_headers,
                ) as response:
                    instance_id = response.headers.get("X-AgentB-Instance-ID")
                    if instance_id:
                        result.instance_ids.add(instance_id)
                    if response.status_code != 200:
                        error_body = response.read().decode(errors="replace")
                        self.state.record_action(
                            self.case_dir,
                            "sse.connect.failed",
                            {
                                "status": response.status_code,
                                "instance_id": instance_id,
                                "response_headers": dict(response.headers),
                                "body": error_body,
                            },
                            action_id=connection_id,
                        )
                        assert response.status_code == 200, (
                            f"SSE HTTP {response.status_code}: {error_body}"
                        )
                    self.state.record_action(
                        self.case_dir,
                        "sse.connected",
                        {
                            "status": response.status_code,
                            "instance_id": instance_id,
                            "response_headers": dict(response.headers),
                        },
                        action_id=connection_id,
                    )
                    for raw in response.iter_lines():
                        if time.monotonic() >= deadline:
                            break
                        if not raw:
                            continue
                        parsed_event: dict[str, Any] | None = None
                        if raw.startswith("data:"):
                            payload_text = raw[5:].strip()
                            if payload_text:
                                try:
                                    candidate = json.loads(payload_text)
                                except json.JSONDecodeError as exc:
                                    self.state.record_action(
                                        self.case_dir,
                                        "sse.decode.failed",
                                        {
                                            "raw": raw,
                                            "exception": str(exc),
                                        },
                                        action_id=connection_id,
                                    )
                                else:
                                    if isinstance(candidate, dict):
                                        parsed_event = candidate
                        self.state.record_stream_event(
                            self.case_dir,
                            raw,
                            parsed_event=parsed_event,
                            connection_id=connection_id,
                        )
                        if raw.startswith("id:"):
                            try:
                                result.last_seq = max(
                                    result.last_seq,
                                    int(raw[3:].strip()),
                                )
                            except ValueError:
                                pass
                            self.state.record_action(
                                self.case_dir,
                                "sse.seq",
                                {"seq": result.last_seq, "raw": raw},
                                action_id=connection_id,
                            )
                            continue
                        if parsed_event is None:
                            if not raw.startswith("data:"):
                                self.state.record_action(
                                    self.case_dir,
                                    "sse.comment",
                                    {"raw": raw},
                                    action_id=connection_id,
                                )
                            continue
                        event = parsed_event
                        result.events.append(event)
                        result.last_seq = max(result.last_seq, int(event.get("seq") or 0))
                        event_type = str(event.get("type") or "")
                        content = event.get("content")
                        metadata = (
                            event.get("metadata")
                            if isinstance(event.get("metadata"), dict)
                            else {}
                        )
                        action_details = {
                            "event_type": event_type,
                            "seq": result.last_seq,
                            "metadata": metadata,
                        }
                        if event_type in {"text_delta", "chat_delta", "thinking_delta"}:
                            result.text += str(content or "")
                            action_details["content_length"] = len(str(content or ""))
                        elif event_type == "tool_call":
                            tool_name = str(metadata.get("tool_name") or "unknown")
                            result.tool_calls.append(tool_name)
                            action_details["tool_name"] = tool_name
                        elif event_type == "tool_res":
                            tool_result = {
                                "tool_name": metadata.get("tool_name"),
                                "success": metadata.get("success", True),
                                "result": metadata.get("result"),
                                "error": metadata.get("error"),
                            }
                            result.tool_results.append(tool_result)
                            action_details["tool_result"] = tool_result
                        elif event_type in TERMINAL_EVENTS:
                            result.terminal_type = event_type
                            result.terminal_content = str(content or "")
                            action_details["terminal_content"] = result.terminal_content
                        self.state.record_action(
                            self.case_dir,
                            "sse.event",
                            action_details,
                            action_id=connection_id,
                        )
                        if event_type in TERMINAL_EVENTS:
                            self.state.add_resource(
                                self.case_dir,
                                "tool_results",
                                result.tool_results,
                            )
                            self.state.record_action(
                                self.case_dir,
                                "sse.terminal",
                                {
                                    "type": result.terminal_type,
                                    "content": result.terminal_content,
                                    "event_count": len(result.events),
                                    "last_seq": result.last_seq,
                                },
                                action_id=connection_id,
                            )
                            return result
            except Exception as exc:
                self.state.record_action(
                    self.case_dir,
                    "sse.disconnected.exception",
                    {
                        "exception_type": type(exc).__name__,
                        "exception": str(exc),
                        "last_seq": result.last_seq,
                    },
                    action_id=connection_id,
                )
                raise
            self.state.record_action(
                self.case_dir,
                "sse.disconnected",
                {
                    "last_seq": result.last_seq,
                    "event_count": len(result.events),
                },
                action_id=connection_id,
            )
            if time.monotonic() >= deadline:
                break
            reconnect += 1
            if reconnect > max_reconnects:
                break
            self.state.record_action(
                self.case_dir,
                "sse.reconnect.scheduled",
                {
                    "reconnect": reconnect,
                    "delay_seconds": min(2 * reconnect, 5),
                    "last_seq": result.last_seq,
                },
            )
            time.sleep(min(2 * reconnect, 5))
        self.state.record_action(
            self.case_dir,
            "sse.timeout",
            {
                "terminal": result.terminal_type,
                "last_seq": result.last_seq,
                "reconnect": reconnect,
            },
        )
        raise AssertionError(
            f"SSE did not reach terminal event; terminal={result.terminal_type}, "
            f"last_seq={result.last_seq}, reconnect={reconnect}"
        )

    def upload_workspace_file(
        self,
        workspace_id: str,
        filename: str,
        content: bytes,
        *,
        affinity: str | int | None = None,
    ) -> dict[str, Any]:
        self.state.record_action(
            self.case_dir,
            "workspace.upload",
            {
                "workspace_id": workspace_id,
                "filename": filename,
                "size": len(content),
                "sha256": sha256_bytes(content),
            },
        )
        response = self.request(
            "POST",
            f"/workspaces/{workspace_id}/files",
            affinity=affinity,
            files={"files": (filename, content, "text/plain")},
        )
        return self.data(response)

    def list_workspace_files(
        self,
        workspace_id: str,
        *,
        affinity: str | int | None = None,
    ) -> Any:
        response = self.request(
            "GET",
            f"/workspaces/{workspace_id}/files",
            affinity=affinity,
        )
        return self.data(response)

    def download_workspace_file(
        self,
        workspace_id: str,
        filename: str,
        *,
        affinity: str | int | None = None,
    ) -> bytes:
        response = self.request(
            "GET",
            f"/workspaces/{workspace_id}/files/{filename}",
            affinity=affinity,
        )
        path = self.case_dir / "artifacts" / filename
        path.write_bytes(response.content)
        self.state.record_action(
            self.case_dir,
            "artifact.saved",
            {
                "artifact": str(path.relative_to(self.case_dir)),
                "filename": filename,
                "size": len(response.content),
                "sha256": sha256_bytes(response.content),
            },
        )
        self.state.add_resource(self.case_dir, "downloaded_file", {
            "name": filename,
            "sha256": hashlib.sha256(response.content).hexdigest(),
        })
        return response.content

    def create_rag_knowledge_base(self, name: str) -> dict[str, Any]:
        self.state.record_action(
            self.case_dir,
            "rag.knowledge_base.create",
            {"name": name},
        )
        response = self.request(
            "POST",
            "/rag/api/knowledge-bases",
            json={"name": name, "description": f"retained blackbox {self.config.run_id}"},
        )
        data = response.json()
        if data.get("code") not in (None, 200):
            raise AssertionError(f"Knowledge base creation failed: {data}")
        result = data.get("data", data)
        kb_id = result.get("id")
        if kb_id is None:
            raise AssertionError(f"Knowledge base response has no id: {data}")
        self.state.add_resource(self.case_dir, "knowledge_base_id", kb_id)
        self.state.record_action(
            self.case_dir,
            "rag.knowledge_base.created",
            {"knowledge_base_id": kb_id, "response": result},
        )
        return result

    def upload_rag_document(self, kb_id: int, filename: str, content: str) -> dict[str, Any]:
        self.state.record_action(
            self.case_dir,
            "rag.document.upload",
            {
                "knowledge_base_id": kb_id,
                "filename": filename,
                "size": len(content.encode("utf-8")),
                "sha256": sha256_bytes(content.encode("utf-8")),
            },
        )
        response = self.request(
            "POST",
            "/rag/api/documents/upload",
            data={"kb_id": str(kb_id)},
            files={"file": (filename, content.encode("utf-8"), "text/plain")},
        )
        body = response.json()
        result = body.get("data", body)
        self.state.add_resource(self.case_dir, "rag_document", result)
        self.state.record_action(
            self.case_dir,
            "rag.document.uploaded",
            {"knowledge_base_id": kb_id, "response": result},
        )
        return result

    def wait_rag_job(self, job_id: int, timeout: float = 180) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: Any = None
        poll_count = 0
        while time.monotonic() < deadline:
            response = self.request("GET", f"/rag/api/jobs/{job_id}")
            body = response.json()
            last = body.get("data", body)
            status = str(last.get("status") or "").lower()
            poll_count += 1
            self.state.record_action(
                self.case_dir,
                "rag.job.poll",
                {
                    "job_id": job_id,
                    "poll_count": poll_count,
                    "status": status,
                    "response": last,
                },
            )
            if status in {"completed", "success", "succeeded", "ready"}:
                self.state.record_action(
                    self.case_dir,
                    "rag.job.completed",
                    {"job_id": job_id, "poll_count": poll_count, "response": last},
                )
                return last
            if status in {"failed", "cancelled"}:
                raise AssertionError(f"RAG ingestion failed: {last}")
            time.sleep(1)
        self.state.record_action(
            self.case_dir,
            "rag.job.timeout",
            {"job_id": job_id, "poll_count": poll_count, "last": last},
        )
        raise AssertionError(f"RAG ingestion timed out: {last}")


def assert_clean_stream(result: StreamResult, *, require_text: bool = True) -> None:
    assert result.terminal_type == "done", (
        f"SSE terminal={result.terminal_type}: {result.terminal_content}"
    )
    if require_text:
        assert result.text.strip(), "SSE completed without user-visible text"
    serialized = json.dumps(
        {"text": result.text, "events": result.events},
        ensure_ascii=False,
    )
    for forbidden in FORBIDDEN_RUNTIME_ERRORS:
        assert forbidden not in serialized, f"forbidden runtime error observed: {forbidden}"
