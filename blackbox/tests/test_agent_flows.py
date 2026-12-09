from __future__ import annotations

import os

import pytest

from agentb_blackbox import assert_clean_stream


def _run_prompt(api, prompt: str, case_id: str):
    session_id, workspace_id, _ = api.create_session(case_id)
    conversation_id = api.create_conversation(session_id, prompt)
    stream = api.stream_conversation(conversation_id, session_id)
    assert_clean_stream(stream)
    return session_id, workspace_id, conversation_id, stream


@pytest.mark.p0
def test_workspace_upload_download_and_document_read(api, case_dir, run_state):
    session_id, workspace_id, _ = api.create_session("workspace")
    token = f"BLACKBOX-{run_state.config.run_id}-DOC"
    filename = f"{token}.txt"
    content = f"AgentB blackbox retained file token={token}\n".encode("utf-8")
    api.upload_workspace_file(workspace_id, filename, content, affinity=session_id)

    files = api.list_workspace_files(workspace_id, affinity=session_id)
    assert filename in str(files), f"uploaded file missing from workspace: {files}"
    downloaded = api.download_workspace_file(
        workspace_id,
        filename,
        affinity=session_id,
    )
    assert downloaded == content

    conversation_id = api.create_conversation(
        session_id,
        f"必须使用 read_file 工具读取工作区文件 {filename}，"
        f"只输出文件中的唯一 token：{token}。不要修改文件。",
    )
    stream = api.stream_conversation(conversation_id, session_id)
    assert_clean_stream(stream)
    assert "read_file" in stream.tool_calls, f"read_file was not called: {stream.tool_calls}"
    assert stream.successful_tool("read_file"), stream.tool_results
    assert token in stream.text
    run_state.add_resource(case_dir, "retained_filename", filename)


@pytest.mark.p0
def test_sql_read_only_query(api, case_dir, run_state):
    session_id, _, conversation_id, stream = _run_prompt(
        api,
        "必须使用 sql_query 执行只读查询：SELECT 1 AS blackbox_ok。"
        "只输出查询结果中的 blackbox_ok 值，不要修改数据库。",
        "sql",
    )
    assert "sql_query" in stream.tool_calls, f"sql_query was not called: {stream.tool_calls}"
    assert stream.successful_tool("sql_query"), stream.tool_results
    assert "1" in stream.text
    run_state.add_resource(case_dir, "conversation_id", conversation_id)


def _alert_prompt() -> str:
    return os.getenv(
        "AGENTB_BLACKBOX_ALERT_PROMPT",
        "任务：在线监测预警智能决策。设施名称：剑山桥zj001；设施ID：772416978399879168；"
        "传感器编号：8；传感器类型：位移传感器（101）；安装位置：剑山桥zj001；"
        "预警类型：监测预警（101002）；预警级别：info；当前值：-2.9297mm；"
        "预警阈值：50mm；单位：mm；regionId：130117562645086219。"
        "必须完成：1）使用 submit_ai_judgment_issue 提交研判问题；"
        "2）使用 document w 生成包含预警概况、数据分析、风险研判、处置建议和跟踪计划的DOCX；"
        "文件必须使用工作区相对路径 剑山桥zj001_监测预警研判报告.docx，不要使用绝对路径；"
        "3）使用 submit_facility_report 提交报告。两个提交动作都必须成功，不要删除任何测试数据。",
    )


@pytest.mark.p0
@pytest.mark.full
def test_monitor_alert_decision_chain(api, case_dir, run_state):
    session_id, _, conversation_id, stream = _run_prompt(
        api,
        _alert_prompt(),
        "monitor-alert",
    )
    required = {
        "submit_ai_judgment_issue",
        "document",
        "submit_facility_report",
    }
    assert required.issubset(set(stream.tool_calls)), (
        f"required tools missing; called={stream.tool_calls}"
    )
    for tool in required:
        assert stream.successful_tool(tool), f"{tool} failed: {stream.tool_results}"
    run_state.add_resource(case_dir, "conversation_id", conversation_id)
    run_state.add_resource(case_dir, "required_tools", sorted(required))


@pytest.mark.p0
@pytest.mark.full
def test_rag_ingestion_and_agent_search(api, case_dir, run_state):
    token = f"RAG-{run_state.config.run_id}"
    kb = api.create_rag_knowledge_base(f"blackbox-{run_state.config.run_id}")
    kb_id = int(kb["id"])
    uploaded = api.upload_rag_document(
        kb_id,
        f"{token}.txt",
        f"Blackbox retrieval token is {token}.",
    )
    ingest = uploaded.get("ingest") or {}
    job_id = ingest.get("job_id") or uploaded.get("job_id")
    assert job_id is not None, f"RAG upload returned no ingest job: {uploaded}"
    api.wait_rag_job(int(job_id))

    session_id, _, _ = api.create_session("rag")
    conversation_id = api.create_conversation(
        session_id,
        f"使用 rag_search 在知识库 kb_id={kb_id} 中搜索 {token}，"
        f"并只输出检索到的 token。不要删除知识库或文档。",
    )
    stream = api.stream_conversation(conversation_id, session_id)
    assert_clean_stream(stream)
    assert "rag_search" in stream.tool_calls, f"rag_search was not called: {stream.tool_calls}"
    assert stream.successful_tool("rag_search"), stream.tool_results
    if run_state.config.require_rag_results:
        assert token in stream.text
    run_state.add_resource(case_dir, "knowledge_base_id", kb_id)
    run_state.add_resource(case_dir, "rag_job_id", job_id)
    run_state.add_resource(
        case_dir,
        "rag_semantic_results_required",
        run_state.config.require_rag_results,
    )
