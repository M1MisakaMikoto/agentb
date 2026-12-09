"""
Tool Executor - 工具执行器

包含：
- 工具执行函数
- 图构建函数
"""
from typing import List, Optional, Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from langgraph.graph import StateGraph, END
import os
import shutil
import fnmatch
import base64
import time
import mimetypes

from ...state import ToolExecutionState, ToolCall
from ...tools.todo_tools import update_todo
from ...tools.rag_tool import execute_rag_search
from ...tools.skill_tool import execute_skill
from ...tools.registry import MCP_TOOLS
from ...tools.document_tools import execute_document
from ...tools.sql_tools import execute_sql_query
from .tool_registry import (
    FILE_TOOLS, EXPLORE_TOOLS, SUBAGENT_TOOLS, WORKSPACE_TOOLS, SPECIAL_TOOLS, SQL_TOOLS,
    is_tool_allowed, get_allowed_tools, _write_tool_event
)
from service.agent_service.prompts.graph_prompts import (
    CHAT_SYSTEM_PROMPT,
    THINK_SYSTEM_PROMPT,
    build_special_tool_messages,
    generate_prompt,
    build_chat_system_prompt,
    build_direct_chat_messages,
)
from service.session_service.canonical import SegmentType
from core.logging import console, open_trace_log

TOOL_EXECUTION_TIMEOUT_SECONDS = 60
SPECIAL_TOOL_TIMEOUT_SECONDS = 120


def _get_subagent_timeout(settings_service) -> int:
    assert settings_service is not None, "子 Agent 调用缺少 settings_service"
    timeout = int(settings_service.get("agent:subagent_timeout_seconds"))
    assert timeout > 0, "子 Agent 超时必须为正整数"
    return timeout

SPECIAL_TOOLS_CONFIG = {
    "thinking": {
        "start_type": SegmentType.THINKING_START,
        "delta_type": SegmentType.THINKING_DELTA,
        "end_type": SegmentType.THINKING_END,
        "content_field": "thinking_content"
    },
    "chat": {
        "start_type": SegmentType.CHAT_START,
        "delta_type": SegmentType.CHAT_DELTA,
        "end_type": SegmentType.CHAT_END,
        "content_field": "chat_content"
    }
}


def _build_child_agent_chat_prompt(
    task_description: str,
    previous_results: list,
    parent_chain_messages: list,
    current_conversation_messages: list,
    user_message: str = "",
    settings_service=None,
) -> tuple:
    """构建子 Agent 的 chat 工具提示词

    使用专用的 CHAT_SYSTEM_PROMPT（用户交互代理），而非决策节点的提示词
    """
    from service.agent_service.prompts.graph_prompts import (
        build_chat_system_prompt,
        build_context_prompt,
    )
    from service.session_service.message_content import get_message_text

    # 使用专用的CHAT_SYSTEM_PROMPT（用户交互代理）
    system_prompt = build_chat_system_prompt(settings_service)

    # 构建简化的上下文（只包含任务、结果和历史，不含工具schema）
    context_parts = []

    # 添加用户原始请求（业务上下文）
    if user_message:
        context_parts.append("## 用户原始请求/业务上下文")
        context_parts.append(user_message)
        context_parts.append("")

    # 添加之前任务的执行结果（始终显示，为空时明确标注）
    context_parts.append("## 之前任务的执行结果")
    if previous_results:
        for idx, result in enumerate(previous_results, 1):
            tool_name = result.get("tool_name", "unknown")
            tool_result = result.get("result", "")
            context_parts.append(f"\n任务{idx}结果 ({tool_name}):")
            if isinstance(tool_result, dict):
                import json
                context_parts.append(json.dumps(tool_result, ensure_ascii=False, indent=2))
            else:
                context_parts.append(str(tool_result))
    else:
        context_parts.append("\n(无之前的执行结果)")

    # 添加历史对话记录（始终显示）
    context_parts.append("\n## 历史对话记录")
    if parent_chain_messages or current_conversation_messages:
        context_prompt = build_context_prompt(
            parent_chain_messages,
            current_conversation_messages,
            task_description or "",
        )
        context_parts.append(context_prompt)
    else:
        context_parts.append("(无历史对话记录)")

    # 用户原始问题放到最后（利用头尾效应）
    if task_description:
        context_parts.append(f"\n## 当前任务\n{task_description}\n")

    context_prompt = "\n".join(context_parts) if context_parts else ""

    return system_prompt, context_prompt


def _build_tool_failure_result(
    tool_name: str,
    error: str,
    *,
    message_context: dict | None = None,
    conversation_id: str | None = None,
    task_description: str = "",
    tool_args: dict | None = None,
) -> dict:
    tool_result = {"result": None, "error": error}
    if message_context:
        send_message = message_context.get("send_message")
        if send_message and tool_name not in SPECIAL_TOOLS:
            send_message("", SegmentType.TOOL_RES, {
                "tool_name": tool_name,
                "result": None,
                "error": error,
                "success": False,
            })
    _write_tool_event(
        conversation_id,
        tool_name,
        "failed",
        task_description=task_description,
        error=error,
    )
    return tool_result


def check_permission(state: ToolExecutionState, workspace_service=None, settings_service=None) -> dict:
    """权限检查"""
    console.section("ToolExec 权限检查")

    tool_name = state["tool_name"]
    workspace_id = state["workspace_id"]
    tool_args = state["tool_args"].copy()
    if "file_name" in tool_args and "file_path" not in tool_args and "path" not in tool_args:
        tool_args["file_path"] = tool_args["file_name"]
    if "file_content" in tool_args and "content" not in tool_args:
        tool_args["content"] = tool_args["file_content"]
    agent_type = state.get("agent_type", "director_agent")
    auto_approve = state.get("auto_approve", False)

    console.info(f"工具: {tool_name}")
    console.info(f"工作区: {workspace_id}")
    console.info(f"Agent 类型: {agent_type}")

    if not is_tool_allowed(tool_name, agent_type, settings_service):
        error_msg = f"工具 '{tool_name}' 不允许被 '{agent_type}' 类型的 Agent 使用"
        console.error(f"工具权限拒绝: {error_msg}")
        return {"permission": "deny", "error": error_msg}

    console.success("工具权限检查通过")

    if tool_name in FILE_TOOLS and workspace_service:
        path_key = "path" if "path" in tool_args else "file_path"
        target_path = tool_args.get(path_key) or tool_args.get("directory")

        if target_path:
            allowed, resolved_path = workspace_service.resolve_path(workspace_id, target_path)
            if not allowed:
                console.error(f"路径验证失败: {resolved_path}")
                return {"permission": "deny", "error": resolved_path}
            console.success(f"路径验证通过: {resolved_path}")
        elif tool_name in {"list_dir", "create_dir"}:
            workspace_dir = workspace_service.get_workspace_dir(workspace_id)
            if not workspace_dir:
                error_msg = f"工作区不存在: {workspace_id}"
                console.error(error_msg)
                return {"permission": "deny", "error": error_msg}
            console.success(f"目录工具默认工作区: {workspace_dir}")

    dangerous_tools = ["delete_file", "execute_command", "modify_system"]

    if tool_name in dangerous_tools and not auto_approve:
        console.warning("危险工具，需要用户确认")
        return {"permission": "ask"}

    if tool_name in dangerous_tools and auto_approve:
        console.info("自动审批已开启，跳过用户确认")

    console.success("权限检查通过")
    return {"permission": "allow"}


def route_by_permission(state: ToolExecutionState) -> str:
    """根据权限路由"""
    return state["permission"]


def ask_user(state: ToolExecutionState) -> dict:
    """询问用户（模拟）"""
    console.info("询问用户确认...")
    console.info(f"是否允许执行 {state['tool_name']}?")
    console.success("模拟用户同意")
    return {"permission": "allow"}


def deny_execution(state: ToolExecutionState, message_context: dict = None) -> dict:
    """拒绝执行"""
    console.error("执行被拒绝")
    error = state.get("error", "Permission denied")
    tool_name = state["tool_name"]
    tool_args = state["tool_args"]
    task_description = state.get("task_description", "")
    
    if message_context:
        send_message = message_context.get("send_message")
        if send_message and tool_name not in SPECIAL_TOOLS:
            send_message("", SegmentType.TOOL_CALL, {
                "tool_name": tool_name,
                "tool_args": tool_args,
                "task_description": task_description
            })
        
        if send_message:
            send_message("", SegmentType.TOOL_RES, {
                "tool_name": tool_name,
                "result": None,
                "error": error,
                "success": False,
                "denied": True
            })
    
    return {"error": error, "result": None}


# 由 acting 层直接处理、不进入 execute_tool 的工具（交互式询问）
EXTERNAL_EXECUTION_TOOLS = {"ask_user_question"}

_PREDICTION_DEBUG_LOG = "debug_tool_execution.log"


def _log_prediction_debug(message: str) -> None:
    """预测类工具的调试日志（控制台 + debug_tool_execution.log）。"""
    import datetime

    line = (
        f"[{datetime.datetime.now().strftime('%H:%M:%S.%f')}] "
        f"[DEBUG-PREDICTION] {message}\n"
    )
    print(f"[DEBUG-PREDICTION] {message}")
    try:
        with open(_PREDICTION_DEBUG_LOG, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
    except OSError:
        pass


def _execute_calculate_bci(tool_args: dict, workspace_id: str) -> dict:
    _log_prediction_debug(f"🔢 calculate_bci CALLED! Args: {tool_args}")
    from service.agent_service.tools.prediction_tools import calculate_bci

    try:
        calculate_args = dict(tool_args)
        calculate_args.setdefault("workspace_id", workspace_id)
        result = calculate_bci(**calculate_args)
        _log_prediction_debug(f"✓ BCI计算成功: {result}")
        return {"result": result, "error": None}
    except Exception as e:
        _log_prediction_debug(f"✗ BCI计算失败: {e}")
        return {"result": None, "error": f"BCI计算失败: {str(e)}"}


def _execute_predict_trend(tool_args: dict) -> dict:
    _log_prediction_debug(f"📈 predict_trend CALLED! Args: {tool_args}")
    from service.agent_service.tools.prediction_tools import predict_trend

    try:
        result = predict_trend(**tool_args)
        _log_prediction_debug(f"✓ 趋势预测成功: {result}")
        return {"result": result, "error": None}
    except Exception as e:
        _log_prediction_debug(f"✗ 趋势预测失败: {e}")
        return {"result": None, "error": f"趋势预测失败: {str(e)}"}


def _execute_query_standard(tool_args: dict) -> dict:
    _log_prediction_debug(f"📚 query_standard CALLED! Args: {tool_args}")
    from service.agent_service.tools.prediction_tools import query_standard

    try:
        result = query_standard(**tool_args)
        _log_prediction_debug(f"✓ 规范查询成功: {result}")
        return {"result": result, "error": None}
    except Exception as e:
        _log_prediction_debug(f"✗ 规范查询失败: {e}")
        return {"result": None, "error": f"规范查询失败: {str(e)}"}


def _execute_bridge_report_parser(tool_args: dict, workspace_id: str) -> dict:
    _log_prediction_debug(f"📄 bridge_report_parser CALLED! Args: {tool_args}")
    from service.agent_service.tools.prediction_tools import execute_bridge_report_parser

    try:
        result = execute_bridge_report_parser(tool_args, workspace_id=workspace_id)
    except Exception as e:
        _log_prediction_debug(f"✗ 报告解析失败: {e}")
        return {"result": None, "error": f"报告解析失败: {str(e)}"}

    inner_result = result.get("result") if result else None
    if inner_result and inner_result.get("success"):
        _log_prediction_debug(
            f"✓ 报告解析成功: {len(inner_result.get('data_source', []))} 个文件"
        )
    elif result and result.get("error"):
        _log_prediction_debug(f"✗ 报告解析失败: {result.get('error')}")
    else:
        _log_prediction_debug("✗ 报告解析结果异常")
    return result


def _execute_call_prediction_agent_logged(
    tool_args: dict, llm_service=None, token_callback=None, message_context: dict = None
) -> dict:
    _log_prediction_debug(f"🎯 call_prediction_agent CALLED! Args: {tool_args}")
    _log_prediction_debug("✅ Prediction Sub-Agent is being invoked...")
    result = _execute_call_prediction_agent(
        tool_args, llm_service, token_callback, message_context
    )
    _log_prediction_debug("✓ Prediction Sub-Agent COMPLETED!")
    return result


def _execute_update_todo(tool_args: dict, workspace_id: str) -> dict:
    return update_todo(
        workspace_id=workspace_id,
        todos=tool_args.get("todos") or [],
        doingIdx=tool_args.get("doingIdx", 0),
    )


def _execute_switch_execution_mode(tool_args: dict) -> dict:
    mode = (tool_args.get("mode") or "").upper()
    reason = tool_args.get("reason") or "agent 决定切换执行模式"
    if mode not in {"PLAN", "DIRECT"}:
        return {"result": None, "error": f"无效的 mode: {mode}"}
    return {
        "result": f"已切换执行模式为 {mode}",
        "error": None,
        "execution_mode": mode,
        "mode_reason": reason,
    }


def _mcp_executor_factory(tool_name: str):
    def factory(ctx: dict):
        return lambda args: _execute_mcp_tool(
            tool_name, args, ctx.get("message_context")
        )

    return factory


def _workspace_executor_factory(tool_name: str):
    def factory(ctx: dict):
        return lambda args: _execute_workspace_tool(
            tool_name,
            args,
            ctx.get("workspace_id") or "",
            ctx.get("workspace_service"),
        )

    return factory


def _make_executor_factories() -> dict:
    """工具名 -> 执行器工厂（工厂接收 ctx，返回 args -> tool_result 的执行器）。

    内置工具与 MCP 上游工具使用同一套注册与分发，不再用 if/elif 链。
    """
    from ...tools.skill_tool import execute_skill

    factories: dict = {
        "read_file": lambda ctx: _execute_read_file,
        "write_file": lambda ctx: _execute_write_file,
        "delete_file": lambda ctx: _execute_delete_file,
        "list_dir": lambda ctx: _execute_list_dir,
        "create_dir": lambda ctx: _execute_create_dir,
        "explore_code": lambda ctx: _execute_explore_code,
        "explore_internet": lambda ctx: _execute_explore_internet,
        "call_explore_agent": lambda ctx: (
            lambda args: _execute_call_explore_agent(
                args,
                ctx.get("llm_service"),
                ctx.get("token_callback"),
                ctx.get("message_context"),
            )
        ),
        "call_review_agent": lambda ctx: (
            lambda args: _execute_call_review_agent(
                args,
                ctx.get("llm_service"),
                ctx.get("token_callback"),
                ctx.get("message_context"),
            )
        ),
        "call_prediction_agent": lambda ctx: (
            lambda args: _execute_call_prediction_agent_logged(
                args,
                ctx.get("llm_service"),
                ctx.get("token_callback"),
                ctx.get("message_context"),
            )
        ),
        "call_plan_agent": lambda ctx: (
            lambda args: _execute_call_plan_agent(
                args,
                ctx.get("llm_service"),
                ctx.get("token_callback"),
                ctx.get("message_context"),
            )
        ),
        "analyze_image": lambda ctx: (
            lambda args: _execute_analyze_image(
                args,
                llm_service=ctx.get("llm_service"),
                workspace_service=ctx.get("workspace_service"),
                workspace_id=ctx.get("workspace_id"),
                message_context=ctx.get("message_context"),
            )
        ),
        "calculate_bci": lambda ctx: (
            lambda args: _execute_calculate_bci(args, ctx.get("workspace_id") or "")
        ),
        "predict_trend": lambda ctx: _execute_predict_trend,
        "query_standard": lambda ctx: _execute_query_standard,
        "bridge_report_parser": lambda ctx: (
            lambda args: _execute_bridge_report_parser(
                args, ctx.get("workspace_id") or ""
            )
        ),
        "rag_search": lambda ctx: execute_rag_search,
        "skill": lambda ctx: execute_skill,
        "document": lambda ctx: (
            lambda args: execute_document(
                args,
                conversation_id=(ctx.get("message_context") or {}).get(
                    "conversation_id"
                ),
                message_context=ctx.get("message_context"),
            )
        ),
        "sql_query": lambda ctx: (
            lambda args: execute_sql_query(args, ctx.get("message_context"))
        ),
        "update_todo": lambda ctx: (
            lambda args: _execute_update_todo(args, ctx.get("workspace_id") or "")
        ),
        "switch_execution_mode": lambda ctx: _execute_switch_execution_mode,
    }
    for name in sorted(WORKSPACE_TOOLS):
        factories[name] = _workspace_executor_factory(name)
    return factories


_BUILTIN_EXECUTOR_FACTORIES = _make_executor_factories()


def _configured_mcp_tool_names() -> list:
    """已登记（配置清单内）的 MCP 工具名；配置读取失败时按默认集合告警降级。"""
    from ...tools.mcp_client import configured_mcp_tools

    try:
        return sorted(configured_mcp_tools())
    except Exception as e:
        console.warning(
            f"[tool_executor] 读取 MCP 工具清单失败，改用默认集合 {sorted(MCP_TOOLS)}：{e}"
        )
        return sorted(MCP_TOOLS)


def build_tool_executors(ctx: dict) -> dict:
    """构建「工具名 -> 执行器」注册表（ctx 提供工作区/LLM/消息上下文）。"""
    factories = dict(_BUILTIN_EXECUTOR_FACTORIES)
    for name in _configured_mcp_tool_names():
        factories[name] = _mcp_executor_factory(name)
    return {name: factory(ctx) for name, factory in factories.items()}


def registered_executor_tool_names() -> frozenset:
    """已注册执行器的工具名集合（供一致性校验与文档使用）。"""
    return frozenset(_BUILTIN_EXECUTOR_FACTORIES) | frozenset(
        _configured_mcp_tool_names()
    )


def execute_tool(state: ToolExecutionState, workspace_service=None, llm_service=None, token_callback: Optional[Callable[[str], None]] = None, message_context: dict = None) -> dict:
    """执行工具"""
    console.section("ToolExec 执行工具")

    if message_context:
        cancel_check = message_context.get("cancel_check")
        if cancel_check:
            cancel_check()

    tool_name = state["tool_name"]
    tool_args = state["tool_args"].copy()
    
    # Log every tool call with full details
    try:
        import datetime
        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
        with open_trace_log() as f:
            f.write(f"\n{'='*80}\n")
            f.write(f"[{timestamp}] === TOOL CALL ===\n")
            f.write(f"Tool Name: {tool_name}\n")
            f.write(f"Tool Args: {tool_args}\n")
            f.write(f"Task Description: {state.get('task_description', '')}\n")
            f.write(f"Is Prediction Agent Call: {tool_name == 'call_prediction_agent'}\n")
            f.flush()
    except Exception as e:
        pass
    
    if "file_name" in tool_args and "file_path" not in tool_args and "path" not in tool_args:
        tool_args["file_path"] = tool_args.pop("file_name")
    if "file_content" in tool_args and "content" not in tool_args:
        tool_args["content"] = tool_args.pop("file_content")
    workspace_id = state["workspace_id"]
    task_description = state.get("task_description", "")
    previous_results = state.get("previous_results", [])
    conversation_id = None
    if message_context:
        conversation_id = message_context.get("conversation_id")

    console.info(f"工具: {tool_name}")
    console.info(f"参数: {tool_args}")
    console.info(f"任务描述: {task_description}")
    console.info(f"之前结果数量: {len(previous_results)}")

    send_message = message_context.get("send_message") if message_context else None

    try:
        if send_message and tool_name not in SPECIAL_TOOLS:
            send_message("", SegmentType.TOOL_CALL, {
                "tool_name": tool_name,
                "tool_args": tool_args,
                "task_description": task_description
            })

        _write_tool_event(
            conversation_id,
            tool_name,
            "started",
            task_description=task_description,
        )

        if tool_name in FILE_TOOLS and workspace_service:
            path_key = "path" if "path" in tool_args else "file_path"
            target_path = tool_args.get(path_key) or tool_args.get("directory")

            if target_path:
                allowed, resolved_path = workspace_service.resolve_path(workspace_id, target_path)
                if allowed:
                    if "path" in tool_args:
                        tool_args["path"] = resolved_path
                    elif "file_path" in tool_args:
                        tool_args["file_path"] = resolved_path
                    elif "directory" in tool_args:
                        tool_args["directory"] = resolved_path
                    console.info(f"路径已解析: {resolved_path}")
                else:
                    console.error(f"路径解析失败: {resolved_path}")
                    return _build_tool_failure_result(
                        tool_name,
                        resolved_path,
                        message_context=message_context,
                        conversation_id=conversation_id,
                        task_description=task_description,
                        tool_args=tool_args,
                    )
            elif tool_name in {"list_dir", "create_dir"}:
                workspace_root = workspace_service.get_workspace_dir(workspace_id)
                if not workspace_root:
                    error_msg = f"工作区不存在: {workspace_id}"
                    console.error(error_msg)
                    return _build_tool_failure_result(
                        tool_name,
                        error_msg,
                        message_context=message_context,
                        conversation_id=conversation_id,
                        task_description=task_description,
                        tool_args=tool_args,
                    )
                tool_args["directory"] = workspace_root
                console.info(f"目录工具默认使用工作区根目录: {workspace_root}")

        if tool_name in EXPLORE_TOOLS and workspace_service:
            workspace_root = workspace_service.get_workspace_dir(workspace_id)
            if workspace_root:
                tool_args["workspace_root"] = workspace_root
                console.info(f"工作区根目录: {workspace_root}")

        if tool_name in {"document", "read_document"} and workspace_service:
            target_path = tool_args.get("file_path")
            if target_path and not os.path.isabs(target_path):
                allowed, resolved_path = workspace_service.resolve_path(workspace_id, target_path)
                if allowed:
                    tool_args["file_path"] = resolved_path
                    console.info(f"[document] 路径已解析: {target_path} -> {resolved_path}")
                else:
                    console.error(f"[document] 路径解析失败: {resolved_path}")

        if tool_name in SPECIAL_TOOLS:
            tool_result = _execute_special_tool(
                tool_name, tool_args, task_description, llm_service, message_context, token_callback
            )
            if tool_result.get("error") is None:
                _write_tool_event(
                    conversation_id,
                    tool_name,
                    "completed",
                    result=tool_result.get("result") or "",
                )
            else:
                _write_tool_event(
                    conversation_id,
                    tool_name,
                    "failed",
                    error=str(tool_result.get("error")),
                )
            return tool_result

        executors = build_tool_executors(
            {
                "workspace_id": workspace_id,
                "workspace_service": workspace_service,
                "llm_service": llm_service,
                "token_callback": token_callback,
                "message_context": message_context,
            }
        )
        executor = executors.get(tool_name)
        if executor is None:
            tool_result = {
                "result": None,
                "error": f"工具 {tool_name} 未注册执行器（可能是版本或配置不匹配）",
            }
            console.error(f"[tool_executor] {tool_result['error']}")
        else:
            tool_result = executor(tool_args)

        if send_message and tool_name not in SPECIAL_TOOLS:
            result_content = tool_result.get("result")
            if result_content is None:
                result_preview = ""
            else:
                result_preview = str(result_content)
            send_message("", SegmentType.TOOL_RES, {
                "tool_name": tool_name,
                "result": result_preview,
                "error": tool_result.get("error"),
                "success": tool_result.get("error") is None
            })

        if tool_result.get("error") is None:
            _write_tool_event(
                conversation_id,
                tool_name,
                "completed",
                result=tool_result.get("result") or "",
            )
        else:
            _write_tool_event(
                conversation_id,
                tool_name,
                "failed",
                error=str(tool_result.get("error")),
            )

        if tool_result.get("error") is None:
            if tool_result.get("result") is None:
                tool_result["result"] = "[工具没有返回内容]"
            elif tool_result.get("result") == "":
                tool_result["result"] = "[工具返回内容为空]"

        # Log tool execution result
        try:
            import datetime
            timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
            result_preview = str(tool_result.get('result', ''))
            error_msg = tool_result.get('error')
            with open_trace_log() as f:
                f.write(f"[{timestamp}] === TOOL RESULT ===\n")
                f.write(f"Tool: {tool_name}\n")
                f.write(f"Success: {error_msg is None}\n")
                if error_msg:
                    f.write(f"Error: {error_msg}\n")
                else:
                    f.write(f"Result (first 500 chars): {result_preview}\n")
                f.write(f"{'='*80}\n\n")
                f.flush()
        except Exception as e:
            pass
        
        return tool_result
    except Exception as exc:
        console.error(f"工具执行异常: {exc}")
        return _build_tool_failure_result(
            tool_name,
            f"工具 {tool_name} 执行异常: {exc}",
            message_context=message_context,
            conversation_id=conversation_id,
            task_description=task_description,
            tool_args=tool_args,
        )


def _push_mcp_alert(message_context: dict, error: str) -> None:
    """把 MCP 服务告警推送到当前会话流。

    使用新增的 system_alert 段：不改动既有段内容，也不进入 done/error 终态集合，
    因此不会影响原有输出与对话终态。
    """
    if not message_context:
        return
    conversation_id = message_context.get("conversation_id")
    if not conversation_id:
        return
    try:
        from singleton import get_message_queue
        from service.session_service.canonical import MessageBuilder, SegmentType
        from ...tools.mcp_health import alert_message

        text = alert_message() or f"上游工具 MCP 服务调用失败：{error}"
        message = MessageBuilder.build(
            role="assistant",
            message_id=f"mcp-alert-{int(time.time() * 1000)}",
            conversation_id=conversation_id,
            session_id=str(message_context.get("session_id") or ""),
            workspace_id=str(message_context.get("workspace_id") or ""),
            msg_type=SegmentType.SYSTEM_ALERT,
            content=text,
            metadata={
                "source": "mcp",
                "service": "upstream_tools",
                "severity": "warning",
                "error": error,
            },
        )
        get_message_queue().publish_sync(message)
    except Exception as e:
        console.warning(f"[mcp] 告警推送失败：{e}")


def _execute_mcp_tool(tool_name: str, tool_args: dict, message_context: dict = None) -> dict:
    """经 MCP 客户端执行上游工具；失败时如实返回错误并重复推送告警。"""
    from ...tools.mcp_client import execute_mcp_tool, mcp_tool_file_args

    args = dict(tool_args)
    # 文件类参数按配置声明（tool_options.<工具>.file_args）解析为工作区绝对路径
    for file_arg in mcp_tool_file_args(tool_name):
        raw_path = args.get(file_arg)
        if not raw_path or os.path.isabs(raw_path):
            continue
        assert message_context, f"MCP 工具 {tool_name} 的 {file_arg} 需要工作区上下文"
        workspace_id = message_context.get("workspace_id")
        workspace_service = message_context.get("workspace_service")
        assert workspace_id and workspace_service, f"MCP 工具 {tool_name} 需要工作区上下文"
        allowed, resolved = workspace_service.resolve_path(workspace_id, raw_path)
        assert allowed, f"文件路径超出工作区：{raw_path} → {resolved}"
        args[file_arg] = resolved

    tool_result = execute_mcp_tool(tool_name, args)
    if tool_result.get("mcp_service_error"):
        # 仅 MCP 服务不可用才重复告警；上游业务错误走普通工具失败路径
        _push_mcp_alert(message_context, tool_result["error"])
    tool_result.pop("mcp_service_error", None)
    return tool_result


def _execute_special_tool(
    tool_name: str,
    tool_args: dict,
    task_description: str,
    llm_service,
    message_context: dict,
    token_callback: Optional[Callable[[str], None]] = None,
) -> dict:
    """处理特殊工具的执行逻辑"""
    if tool_name not in SPECIAL_TOOLS:
        return {"result": f"未知特殊工具: {tool_name}", "error": f"Unknown special tool: {tool_name}"}

    config = SPECIAL_TOOLS[tool_name]
    send_message = message_context.get("send_message") if message_context else None

    if tool_name == "thinking":
        return _execute_thinking_tool(tool_name, tool_args, task_description, llm_service, message_context, config)
    
    if tool_name == "chat":
        return _execute_chat_tool(tool_name, tool_args, task_description, llm_service, message_context, config)

    return {"result": f"特殊工具 {tool_name} 未实现", "error": f"Special tool {tool_name} not implemented"}


def _execute_thinking_tool(
    tool_name: str,
    tool_args: dict,
    task_description: str,
    llm_service,
    message_context: dict,
    config: dict,
) -> dict:
    """处理thinking工具的特殊逻辑"""
    parent_chain_messages = message_context.get("parent_chain_messages", []) if message_context else []
    current_conversation_messages = message_context.get("current_conversation_messages", []) if message_context else []
    current_user_message_text = message_context.get("current_user_message_text", "") if message_context else ""
    previous_results = tool_args.get("previous_results", []) if tool_args else []
    
    next_task = task_description
    if tool_args:
        next_task = tool_args.get("next_task") or tool_args.get("description") or task_description
    
    print(f"[Thinking] parent_chain_messages count: {len(parent_chain_messages)}")
    print(f"[Thinking] current_conversation_messages count: {len(current_conversation_messages)}")
    print(f"[Thinking] next_task: {next_task}")
    
    if not llm_service:
        result = f"思考任务: {next_task} (LLM 服务未配置)"
        console.info(f"结果: {result}")
        return {"result": result, "error": None}

    console.info(f"调用 LLM 进行思考，任务: {next_task}")
    send_message = message_context.get("send_message") if message_context else None

    if send_message:
        send_message("", config["start_type"], {
            "task_description": next_task,
            "is_start": True
        })

    try:
        import datetime
        _, full_prompt = _build_child_agent_chat_prompt(
            task_description=next_task,
            previous_results=previous_results,
            parent_chain_messages=parent_chain_messages,
            current_conversation_messages=current_conversation_messages,
            user_message=current_user_message_text,
            settings_service=message_context.get("settings_service") if message_context else None,
        )
        messages = [{"role": "user", "content": full_prompt}]

        agent_type_for_log = message_context.get("agent_type", "child_agent") if message_context else "child_agent"
        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
        
        with open_trace_log() as f:
            f.write(f"\n{'='*80}\n")
            f.write(f"[{timestamp}] === COMPLETE PROMPT FOR LLM CALL (CHILD AGENT) ===\n")
            f.write(f"Agent Type: {agent_type_for_log}\n")
            f.write(f"Tool: thinking\n")
            f.write(f"Task Description: {next_task}\n")
            f.write(f"\n{'='*40} SYSTEM PROMPT {'='*40}\n")
            f.write(THINK_SYSTEM_PROMPT)
            f.write(f"\n\n{'='*40} USER MESSAGE {'='*40}\n")
            f.write(full_prompt)
            f.write(f"\n{'='*80}\n")
            f.flush()

        thinking_call_id = datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        token_count = 0
        total_chars = 0
        thinking_start_time = datetime.datetime.now()
        
        with open_trace_log() as f:
            f.write(f"\n[{timestamp}] === 🔍 DIAGNOSTIC: THINKING TOOL START ===\n")
            f.write(f"[{timestamp}] 🆔 Call ID: {thinking_call_id}\n")
            f.write(f"[{timestamp}] 📝 Task: {next_task}\n")
            f.write(f"[{timestamp}] 📊 Context size:\n")
            f.write(f"  - parent_chain_messages: {len(parent_chain_messages)} msgs\n")
            f.write(f"  - current_conversation_messages: {len(current_conversation_messages)} msgs\n")
            f.write(f"[{timestamp}] ⚙️  Config: start_type={config['start_type'].value}, delta_type={config['delta_type'].value}, end_type={config['end_type'].value}\n")
            f.flush()

        def thinking_token_callback(token: str):
            nonlocal token_count, total_chars
            token_count += 1
            total_chars += len(token)
            
            if send_message:
                send_message(token, config["delta_type"], {
                    "task_description": next_task,
                    "is_delta": True
                })
                
                if token_count % 50 == 0:  # 每50个token记录一次
                    cb_timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
                    with open_trace_log() as f:
                        f.write(f"[{cb_timestamp}] 🔄 THINKING TOKEN CALLBACK [{thinking_call_id}]\n")
                        f.write(f"  - token #{token_count}, chars so far: {total_chars}\n")
                        f.write(f"  - current token: {token}\n")
                        f.flush()

        result = ""
        for chunk in llm_service.chat_stream(messages, THINK_SYSTEM_PROMPT, thinking_token_callback):
            result += chunk

        thinking_end_time = datetime.datetime.now()
        thinking_duration = (thinking_end_time - thinking_start_time).total_seconds()
        
        console.success("思考完成")

        with open_trace_log() as f:
            end_ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
            f.write(f"\n[{end_ts}] === 🔍 DIAGNOSTIC: THINKING TOOL COMPLETE ===\n")
            f.write(f"[{end_ts}] 🆔 Call ID: {thinking_call_id}\n")
            f.write(f"[{end_ts}] ⏱️  Duration: {thinking_duration:.3f}s\n")
            f.write(f"[{end_ts}] 📊 Token stats:\n")
            f.write(f"  - total tokens sent: {token_count}\n")
            f.write(f"  - total characters: {total_chars}\n")
            f.write(f"  - result length: {len(result)} chars\n")
            f.write(f"[{end_ts}] 📝 Result: {result}\n")
            f.flush()

        if send_message:
            send_message("", config["end_type"], {
                "task_description": next_task,
                "is_end": True,
                "result": result
            })

        return {"result": result, "error": None}

    except Exception as e:
        console.error(f"LLM 调用失败: {e}")
        if send_message:
            send_message("", config["end_type"], {
                "task_description": next_task,
                "is_end": True,
                "error": str(e)
            })
        return {"result": f"思考失败: {e}", "error": str(e)}


def _execute_chat_tool(
    tool_name: str,
    tool_args: dict,
    task_description: str,
    llm_service,
    message_context: dict,
    config: dict,
) -> dict:
    """处理chat工具的特殊逻辑

    🔧 关键修复：
    - 直接使用当前 agent 的完整提示词
    - 在底部注入：当前任务是向用户回复（主题：...）
    """
    if not llm_service:
        result = f"回复任务: {task_description} (LLM 服务未配置)"
        console.info(f"结果: {result}")
        return {"result": result, "error": None}

    # 从 config(state) 获取完整状态
    state = config if isinstance(config, dict) else {}
    agent_type = message_context.get("agent_type", "child_agent") if message_context else "child_agent"

    # 获取主题
    chat_topic = (
        tool_args.get("description")
        or tool_args.get("next_task")
        or tool_args.get("topic")
        or task_description
        or "向用户输出回复"
    )

    # 🔧 修复：自动从state获取工具执行结果，不依赖LLM手动传previous_results
    # 优先用传入的previous_results，为空则从tool_history中提取最近的工具结果（包含失败结果）
    previous_results = state.get("previous_results", []) or []
    if not previous_results:
        tool_history = state.get("tool_history", []) or []
        if tool_history:
            previous_results = []
            for item in tool_history:
                result_entry = {"tool_name": item.get("tool_name", "unknown")}
                if item.get("error"):
                    result_entry["result"] = f"执行失败: {item.get('error')}"
                    if item.get("result"):
                        result_entry["result"] += f"\n结果: {item.get('result')}"
                else:
                    result_entry["result"] = item.get("result", "")
                previous_results.append(result_entry)

    # 获取原始用户请求/业务上下文
    user_message = state.get("user_message", "") or ""
    # 如果当前是director agent直接调用chat，还需要把last_tool_result（最近一次工具错误/结果）带上
    last_tool_result = state.get("last_tool_result", "")
    if last_tool_result and not any(str(last_tool_result) in str(r.get("result", "")) for r in previous_results):
        previous_results.append({
            "tool_name": state.get("last_tool_name", "last_tool"),
            "result": last_tool_result
        })

    parent_chain_messages = message_context.get("parent_chain_messages", []) if message_context else []
    current_conversation_messages = message_context.get("current_conversation_messages", []) if message_context else []
    settings_service = message_context.get("settings_service") if message_context else None

    # 构建chat专用提示词（使用CHAT_SYSTEM_PROMPT，不含工具schema）
    system_prompt, context_prompt = _build_child_agent_chat_prompt(
        task_description=chat_topic,
        previous_results=previous_results,
        parent_chain_messages=parent_chain_messages,
        current_conversation_messages=current_conversation_messages,
        user_message=user_message,
        settings_service=settings_service,
    )

    # 🔧 关键：在底部注入任务主题 + 结构化回答要求
    task_injection = f"""\
\n\n## 当前任务
当前任务是向用户回复（主题：{chat_topic}）

**回答结构要求**：默认采用「总-分」或「总-分-总」结构：
1. 先用1-2句直接给出核心结论（用户不滚动就能看到重点）
2. 再按要点分条展开说明，每点一个主题
3. 复杂任务末尾可加1句总结或下一步指引

**格式要求**：默认使用 Markdown 格式——**加粗**重点、列表分点、`包裹路径`、```代码块```"""

    console.info(f"[chat] 使用完整提示词，注入主题: {chat_topic}")
    console.info(f"[chat] agent: {agent_type}, previous_results: {len(previous_results)} 条")

    send_message = message_context.get("send_message") if message_context else None

    if send_message:
        send_message("", config["start_type"], {
            "task_description": f"输出最终回复: {chat_topic}",
            "is_start": True
        })

    try:
        import datetime

        # 检测是否有多模态内容（图片等），有则使用 parts 格式
        multimodal_parts = tool_args.get("multimodal_parts")
        if multimodal_parts:
            messages = build_direct_chat_messages(
                task_description=context_prompt + task_injection,
                parent_chain_messages=parent_chain_messages,
                current_conversation_messages=current_conversation_messages,
                multimodal_parts=multimodal_parts,
                message_context=message_context,
            )
        else:
            messages = [{"role": "user", "content": context_prompt + task_injection}]

        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')

        with open_trace_log() as f:
            f.write(f"\n{'='*80}\n")
            f.write(f"[{timestamp}] === CHAT TOOL REQUEST (CHILD AGENT: {agent_type}) ===\n")
            f.write(f"[{timestamp}] Topic: {chat_topic}\n")
            f.write(f"[{timestamp}] Previous results: {len(previous_results)} items\n")
            f.write(f"\n[{'='*40} SYSTEM PROMPT {'='*40}\n")
            f.write(system_prompt if system_prompt else "(empty)")
            f.write(f"\n[{'='*40} USER MESSAGE + TASK INJECTION {'='*40}\n")
            f.write(context_prompt + task_injection)
            f.write(f"\n{'='*80}\n")
            f.flush()

        def chat_token_callback(token: str):
            if send_message:
                send_message(token, config["delta_type"], {
                    "task_description": f"输出最终回复: {chat_topic}",
                    "is_delta": True
                })

        result = ""
        for chunk in llm_service.chat_stream(messages, system_prompt, chat_token_callback):
            result += chunk

        console.success("对话回复完成")

        if send_message:
            send_message("", config["end_type"], {
                "task_description": f"输出最终回复: {chat_topic}",
                "is_end": True,
                "result": result
            })

        return {"result": result, "error": None}

    except Exception as e:
        console.error(f"LLM 调用失败: {e}")
        if send_message:
            send_message("", config["end_type"], {
                "task_description": f"输出最终回复: {chat_topic}",
                "is_end": True,
                "error": str(e)
            })
        return {"result": f"对话回复失败: {e}", "error": str(e)}


def _execute_analyze_image(
    tool_args: dict,
    llm_service=None,
    workspace_service=None,
    workspace_id: str = None,
    message_context: dict = None,
) -> dict:
    """执行 analyze_image 工具：读取工作区图片并以原生多模态交给主模型分析，返回文本结果。

    失败返回 error 文本（不终止会话），由模型自行决定下一步。
    """
    image_path = tool_args.get("image_path")
    task = tool_args.get("task")
    if not image_path:
        return {"result": None, "error": "analyze_image 缺少必填参数 image_path（工作区相对路径）"}
    if not task:
        return {"result": None, "error": "analyze_image 缺少必填参数 task（分析要求）"}
    if workspace_service is None or not workspace_id:
        return {"result": None, "error": "analyze_image 无法解析工作区：缺少 workspace_service/workspace_id"}
    if llm_service is None:
        return {"result": None, "error": "analyze_image 无法执行：LLM 服务未配置"}

    allowed, resolved_path = workspace_service.resolve_path(workspace_id, image_path)
    if not allowed:
        return {"result": None, "error": f"analyze_image 路径不允许（越界或不存在）: {resolved_path}"}
    if not os.path.isfile(resolved_path):
        return {"result": None, "error": f"analyze_image 文件不存在: {resolved_path}"}

    try:
        mime_type = mimetypes.guess_type(resolved_path)[0] or "application/octet-stream"
        with open(resolved_path, "rb") as fh:
            data_url = f"data:{mime_type};base64,{base64.b64encode(fh.read()).decode('utf-8')}"
        parts = [
            {"type": "text", "text": task},
            {"type": "image", "image_url": data_url, "name": os.path.basename(resolved_path)},
        ]
        messages = build_direct_chat_messages(
            task_description=task,
            parent_chain_messages=[],
            current_conversation_messages=[],
            multimodal_parts=parts,
        )
        from core.logging.multimodal_diag import log_multimodal_tool_executed
        log_multimodal_tool_executed(
            image_path=os.path.basename(resolved_path),
            conversation_id=(message_context or {}).get("conversation_id"),
        )
        settings_service = (message_context or {}).get("settings_service")
        system_prompt = build_chat_system_prompt(settings_service)
        response_text = llm_service.chat(messages=messages, system_prompt=system_prompt)
        return {"result": str(response_text), "error": None}
    except Exception as e:
        return {"result": None, "error": f"analyze_image 执行失败: {type(e).__name__}: {e}"}


def _execute_read_file(tool_args: dict) -> dict:
    """执行 read_file 工具"""
    file_path = tool_args.get("file_path") or tool_args.get("path")
    if not file_path:
        return {"result": None, "error": "缺少 file_path 参数"}
    
    encoding = tool_args.get("encoding", "utf-8")
    start_line = tool_args.get("start_line", 1)
    end_line = tool_args.get("end_line")
    
    console.info(f"read_file: {file_path}")
    
    try:
        if not os.path.exists(file_path):
            return {"result": None, "error": f"文件不存在: {file_path}"}
        
        if not os.path.isfile(file_path):
            return {"result": None, "error": f"路径不是文件: {file_path}"}
        
        with open(file_path, "r", encoding=encoding) as f:
            lines = f.readlines()
        
        total_lines = len(lines)
        start_idx = max(0, start_line - 1)
        end_idx = end_line if end_line else total_lines
        
        selected_lines = lines[start_idx:end_idx]
        
        result_lines = []
        for i, line in enumerate(selected_lines, start=start_idx + 1):
            result_lines.append(f"{i:6d}\t{line.rstrip()}")
        
        content = "\n".join(result_lines)
        if end_line is None or end_line >= total_lines:
            summary = f"文件共 {total_lines} 行，已读取全部内容"
        else:
            summary = f"文件共 {total_lines} 行，已读取第 {start_line}-{end_line} 行"
        
        console.success(f"read_file 成功: {summary}")
        return {"result": f"{summary}\n\n{content}", "error": None}
    
    except UnicodeDecodeError:
        return {"result": None, "error": f"文件编码错误，无法用 {encoding} 解码"}
    except Exception as e:
        console.error(f"read_file 失败: {e}")
        return {"result": None, "error": f"读取文件失败: {str(e)}"}


def _execute_write_file(tool_args: dict) -> dict:
    """执行 write_file 工具"""
    file_path = tool_args.get("file_path") or tool_args.get("path")
    if not file_path:
        return {"result": None, "error": "缺少 file_path 参数"}
    
    content = tool_args.get("content")
    if content is None:
        return {"result": None, "error": "缺少 content 参数"}
    
    mode = tool_args.get("mode", "write")
    encoding = tool_args.get("encoding", "utf-8")
    
    console.info(f"write_file: {file_path}, mode: {mode}")
    
    try:
        dir_path = os.path.dirname(file_path)
        if dir_path and not os.path.exists(dir_path):
            os.makedirs(dir_path, exist_ok=True)
        
        write_mode = "a" if mode == "append" else "w"
        with open(file_path, write_mode, encoding=encoding) as f:
            f.write(content)
        
        action = "追加" if mode == "append" else "写入"
        console.success(f"write_file 成功: {action} {len(content)} 字符")
        return {"result": f"文件{action}成功: {file_path}", "error": None}
    
    except Exception as e:
        console.error(f"write_file 失败: {e}")
        return {"result": None, "error": f"写入文件失败: {str(e)}"}


def _execute_delete_file(tool_args: dict) -> dict:
    """执行 delete_file 工具"""
    file_path = tool_args.get("file_path") or tool_args.get("path")
    if not file_path:
        return {"result": None, "error": "缺少 file_path 参数"}
    
    console.info(f"delete_file: {file_path}")
    
    try:
        if not os.path.exists(file_path):
            return {"result": None, "error": f"路径不存在: {file_path}"}
        
        if os.path.isfile(file_path):
            os.remove(file_path)
            console.success("delete_file 成功: 已删除文件")
            return {"result": f"文件已删除: {file_path}", "error": None}
        elif os.path.isdir(file_path):
            shutil.rmtree(file_path)
            console.success("delete_file 成功: 已删除目录及其内容")
            return {"result": f"目录已删除: {file_path}", "error": None}
        else:
            return {"result": None, "error": f"未知文件类型: {file_path}"}
    
    except Exception as e:
        print(f"[ToolExec] delete_file 失败: {e}")
        return {"result": None, "error": f"删除失败: {str(e)}"}


def _execute_list_dir(tool_args: dict) -> dict:
    """执行 list_dir 工具"""
    dir_path = tool_args.get("directory") or tool_args.get("path") or tool_args.get("dir_path")
    if not dir_path:
        return {"result": None, "error": "缺少 directory 参数"}
    
    recursive = tool_args.get("recursive", False)
    show_hidden = tool_args.get("show_hidden", False)
    
    print(f"[ToolExec] list_dir: {dir_path}, recursive: {recursive}")
    
    try:
        if not os.path.exists(dir_path):
            return {"result": None, "error": f"目录不存在: {dir_path}"}
        
        if not os.path.isdir(dir_path):
            return {"result": None, "error": f"路径不是目录: {dir_path}"}
        
        result_lines = []
        file_count = 0
        dir_count = 0
        
        if recursive:
            for root, dirs, files in os.walk(dir_path):
                if not show_hidden:
                    dirs[:] = [d for d in dirs if not d.startswith(".")]
                    files = [f for f in files if not f.startswith(".")]
                
                rel_root = os.path.relpath(root, dir_path)
                if rel_root == ".":
                    rel_root = ""
                
                for d in sorted(dirs):
                    dir_count += 1
                    prefix = f"{rel_root}/" if rel_root else ""
                    result_lines.append(f"📁 {prefix}{d}/")
                
                for f in sorted(files):
                    file_count += 1
                    prefix = f"{rel_root}/" if rel_root else ""
                    result_lines.append(f"📄 {prefix}{f}")
        else:
            entries = os.listdir(dir_path)
            if not show_hidden:
                entries = [e for e in entries if not e.startswith(".")]
            
            for entry in sorted(entries):
                full_path = os.path.join(dir_path, entry)
                if os.path.isdir(full_path):
                    dir_count += 1
                    result_lines.append(f"📁 {entry}/")
                else:
                    file_count += 1
                    result_lines.append(f"📄 {entry}")
        
        summary = f"目录: {dir_path}\n共 {dir_count} 个目录, {file_count} 个文件"
        content = "\n".join(result_lines) if result_lines else "(空目录)"
        
        print(f"[ToolExec] list_dir 成功: {dir_count} 目录, {file_count} 文件")
        return {"result": f"{summary}\n\n{content}", "error": None}
    
    except Exception as e:
        print(f"[ToolExec] list_dir 失败: {e}")
        return {"result": None, "error": f"列出目录失败: {str(e)}"}


def _execute_create_dir(tool_args: dict) -> dict:
    """执行 create_dir 工具"""
    dir_path = tool_args.get("directory") or tool_args.get("path") or tool_args.get("dir_path")
    if not dir_path:
        return {"result": None, "error": "缺少 directory 参数"}
    
    print(f"[ToolExec] create_dir: {dir_path}")
    
    try:
        if os.path.exists(dir_path):
            if os.path.isdir(dir_path):
                return {"result": f"目录已存在: {dir_path}", "error": None}
            else:
                return {"result": None, "error": f"路径已存在但不是目录: {dir_path}"}
        
        os.makedirs(dir_path, exist_ok=True)
        print(f"[ToolExec] create_dir 成功")
        return {"result": f"目录已创建: {dir_path}", "error": None}
    
    except Exception as e:
        print(f"[ToolExec] create_dir 失败: {e}")
        return {"result": None, "error": f"创建目录失败: {str(e)}"}


def _execute_explore_code(tool_args: dict) -> dict:
    """执行 explore_code 工具"""
    import glob as glob_module
    import re
    
    workspace_root = tool_args.get("workspace_root", ".")
    query = tool_args.get("query", "")
    search_type = tool_args.get("search_type", "file")
    max_results = tool_args.get("max_results", 20)
    file_pattern = tool_args.get("file_pattern", "**/*.py")
    
    print(f"[ToolExec] explore_code: query={query}, type={search_type}")
    
    try:
        findings = []
        
        if search_type == "file":
            pattern = file_pattern if file_pattern else "**/*"
            matches = glob_module.glob(
                os.path.join(workspace_root, pattern),
                recursive=True
            )
            for m in matches[:max_results]:
                if os.path.isfile(m):
                    rel_path = os.path.relpath(m, workspace_root)
                    findings.append({
                        "path": rel_path,
                        "type": "file",
                        "match": os.path.basename(m)
                    })
        
        elif search_type == "code":
            if not query:
                return {"result": None, "error": "code 搜索需要 query 参数"}
            
            pattern = file_pattern if file_pattern else "**/*.py"
            matches = glob_module.glob(
                os.path.join(workspace_root, pattern),
                recursive=True
            )
            
            try:
                regex = re.compile(query, re.IGNORECASE)
            except re.error:
                regex = re.compile(re.escape(query), re.IGNORECASE)
            
            for file_path in matches:
                if not os.path.isfile(file_path):
                    continue
                if len(findings) >= max_results:
                    break
                
                try:
                    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                        for line_num, line in enumerate(f, 1):
                            if regex.search(line):
                                rel_path = os.path.relpath(file_path, workspace_root)
                                findings.append({
                                    "path": rel_path,
                                    "type": "code",
                                    "line": line_num,
                                    "content": line.strip()
                                })
                                if len(findings) >= max_results:
                                    break
                except Exception:
                    continue
        
        elif search_type == "structure":
            pattern = file_pattern if file_pattern else "**/*.py"
            matches = glob_module.glob(
                os.path.join(workspace_root, pattern),
                recursive=True
            )
            
            structure_patterns = {
                "class": re.compile(r"^\s*class\s+(\w+)"),
                "def": re.compile(r"^\s*(?:async\s+)?def\s+(\w+)"),
                "import": re.compile(r"^\s*(?:from|import)\s+([\w.]+)"),
            }
            
            for file_path in matches:
                if not os.path.isfile(file_path):
                    continue
                if len(findings) >= max_results:
                    break
                
                try:
                    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                        rel_path = os.path.relpath(file_path, workspace_root)
                        file_structures = {"path": rel_path, "classes": [], "functions": [], "imports": []}
                        
                        for line in f:
                            for struct_type, pattern in structure_patterns.items():
                                match = pattern.match(line)
                                if match:
                                    file_structures[f"{struct_type}s"].append(match.group(1))
                        
                        if any([file_structures["classes"], file_structures["functions"], file_structures["imports"]]):
                            findings.append(file_structures)
                except Exception:
                    continue
        
        else:
            return {"result": None, "error": f"不支持的搜索类型: {search_type}"}
        
        if not findings:
            return {"result": "未找到匹配结果", "error": None}
        
        result_lines = [f"探索结果 (类型: {search_type}, 共 {len(findings)} 项):\n"]
        
        for item in findings:
            if item["type"] == "file":
                result_lines.append(f"  📄 {item['path']}")
            elif item["type"] == "code":
                result_lines.append(f"  📍 {item['path']}:{item['line']}")
                result_lines.append(f"     {item['content']}")
            elif "classes" in item:
                result_lines.append(f"  📁 {item['path']}")
                if item["classes"]:
                    result_lines.append(f"     Classes: {', '.join(item['classes'])}")
                if item["functions"]:
                    result_lines.append(f"     Functions: {', '.join(item['functions'])}")
        
        result = "\n".join(result_lines)
        print(f"[ToolExec] explore_code 成功: {len(findings)} 项结果")
        return {"result": result, "error": None}
    
    except Exception as e:
        print(f"[ToolExec] explore_code 失败: {e}")
        return {"result": None, "error": f"探索失败: {str(e)}"}


def _execute_explore_internet(tool_args: dict) -> dict:
    """执行 explore_internet 工具 - 使用 DuckDuckGo 搜索互联网"""
    query = tool_args.get("query") or tool_args.get("description") or tool_args.get("task_description")
    if not query:
        return {"result": None, "error": "缺少 query 参数"}
    
    max_results = tool_args.get("max_results", 5)
    
    print(f"[ToolExec] explore_internet: {query}, max_results: {max_results}")
    
    try:
        from duckduckgo_search import DDGS
        
        results = []
        with DDGS() as ddgs:
            search_results = list(ddgs.text(query, max_results=max_results))
        
        if not search_results:
            return {"result": "未找到相关结果", "error": None}
        
        result_lines = [f"互联网搜索结果 (查询: {query}, 共 {len(search_results)} 项):\n"]
        
        for i, item in enumerate(search_results, 1):
            title = item.get("title", "无标题")
            href = item.get("href", "")
            body = item.get("body", "")
            
            result_lines.append(f"{i}. {title}")
            if href:
                result_lines.append(f"   链接: {href}")
            if body:
                result_lines.append(f"   摘要: {body}")
            result_lines.append("")
        
        result = "\n".join(result_lines)
        print(f"[ToolExec] explore_internet 成功: {len(search_results)} 项结果")
        return {"result": result, "error": None}
    
    except ImportError:
        error_msg = "duckduckgo-search 库未安装，请运行: pip install duckduckgo-search"
        print(f"[ToolExec] explore_internet 失败: {error_msg}")
        return {"result": None, "error": error_msg}
    
    except Exception as e:
        print(f"[ToolExec] explore_internet 失败: {e}")
        return {"result": None, "error": f"搜索失败: {str(e)}"}


def _execute_call_explore_agent(tool_args: dict, llm_service=None, token_callback: Optional[Callable[[str], None]] = None, message_context: dict = None) -> dict:
    """执行 call_explore_agent 工具 - 切换到探索 Agent Graph"""
    task_description = tool_args.get("task_description")
    if not task_description:
        return {"result": None, "error": "缺少 task_description 参数"}

    print(f"[ToolExec] call_explore_agent: {task_description}")

    if llm_service is None:
        return {"result": None, "error": "LLM 服务未配置，无法执行子代理任务"}

    workspace_id = None
    parent_chain_messages = []
    current_conversation_messages = []
    settings_service = None
    if message_context:
        workspace_id = message_context.get("workspace_id")
        parent_chain_messages = message_context.get("parent_chain_messages") or []
        current_conversation_messages = message_context.get("current_conversation_messages") or []
        settings_service = message_context.get("settings_service")

    if not workspace_id:
        return {"result": None, "error": "缺少 workspace_id，无法切换到探索 Agent Graph"}

    subagent_timeout = _get_subagent_timeout(settings_service)

    try:
        from ..agent_graphs import run_agent_graph
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                run_agent_graph,
                "explore_agent",
                task_description,
                workspace_id,
                llm_service,
                token_callback,
                "accumulate",
                3,
                settings_service,
                message_context,
                parent_chain_messages,
                current_conversation_messages,
                False,
            )
            try:
                outcome = future.result(timeout=subagent_timeout)
            except FutureTimeoutError:
                future.cancel()
                outcome = {
                    "kind": "graph",
                    "status": "failed",
                    "payload": None,
                    "produced_user_reply": False,
                    "exit_info": {
                        "code": "subgraph_timeout",
                        "message": f"explore_agent 子图执行超时（{subagent_timeout}秒）",
                        "details": {"agent_type": "explore_agent", "timeout_seconds": subagent_timeout},
                    },
                }
        if outcome.get("status") == "failed":
            exit_info = outcome.get("exit_info") or {}
            error_msg = exit_info.get("message") or exit_info.get("code") or "子代理执行失败"
            print(f"[ToolExec] call_explore_agent 失败: {error_msg}")
            return {"result": None, "error": error_msg, "outcome": outcome}
        result = outcome.get("payload") or ""
        print(f"[ToolExec] call_explore_agent 完成")
        return {"result": result, "error": None, "outcome": outcome}

    except Exception as e:
        print(f"[ToolExec] call_explore_agent 失败: {e}")
        return {"result": None, "error": f"子代理执行失败: {str(e)}"}


def _execute_call_review_agent(tool_args: dict, llm_service=None, token_callback: Optional[Callable[[str], None]] = None, message_context: dict = None) -> dict:
    """执行 call_review_agent 工具 - 切换到审查 Agent Graph"""
    task_description = tool_args.get("task_description")
    if not task_description:
        return {"result": None, "error": "缺少 task_description 参数"}

    print(f"[ToolExec] call_review_agent: {task_description}")

    if llm_service is None:
        return {"result": None, "error": "LLM 服务未配置，无法执行子代理任务"}

    workspace_id = None
    parent_chain_messages = []
    current_conversation_messages = []
    settings_service = None
    if message_context:
        workspace_id = message_context.get("workspace_id")
        parent_chain_messages = message_context.get("parent_chain_messages") or []
        current_conversation_messages = message_context.get("current_conversation_messages") or []
        settings_service = message_context.get("settings_service")

    if not workspace_id:
        return {"result": None, "error": "缺少 workspace_id，无法切换到审查 Agent Graph"}

    subagent_timeout = _get_subagent_timeout(settings_service)

    try:
        from ..agent_graphs import run_agent_graph
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                run_agent_graph,
                "review_agent",
                task_description,
                workspace_id,
                llm_service,
                token_callback,
                "accumulate",
                3,
                settings_service,
                message_context,
                parent_chain_messages,
                current_conversation_messages,
                False,
            )
            try:
                outcome = future.result(timeout=subagent_timeout)
            except FutureTimeoutError:
                future.cancel()
                outcome = {
                    "kind": "graph",
                    "status": "failed",
                    "payload": None,
                    "produced_user_reply": False,
                    "exit_info": {
                        "code": "subgraph_timeout",
                        "message": f"review_agent 子图执行超时（{subagent_timeout}秒）",
                        "details": {"agent_type": "review_agent", "timeout_seconds": subagent_timeout},
                    },
                }
        if outcome.get("status") == "failed":
            exit_info = outcome.get("exit_info") or {}
            error_msg = exit_info.get("message") or exit_info.get("code") or "子代理执行失败"
            print(f"[ToolExec] call_review_agent 失败: {error_msg}")
            return {"result": None, "error": error_msg, "outcome": outcome}
        result = outcome.get("payload") or ""
        print(f"[ToolExec] call_review_agent 完成")
        return {"result": result, "error": None, "outcome": outcome}

    except Exception as e:
        print(f"[ToolExec] call_review_agent 失败: {e}")
        return {"result": None, "error": f"子代理执行失败: {str(e)}"}


def _execute_call_plan_agent(tool_args: dict, llm_service=None, token_callback=None, message_context: dict = None) -> dict:
    """执行 call_plan_agent 工具 - 切换到计划 Agent Graph（V4）。

    计划子代理每次重新生成完整计划；执行器在收到 text 输出后把计划写入
    plan.md（plan_file_service.create_plan），并以计划内容作为工具结果回传。
    """
    task_description = tool_args.get("task_description")
    feedback = tool_args.get("feedback") or ""
    if not task_description:
        return {"result": None, "error": "缺少 task_description 参数"}

    if feedback:
        task_description = f"{task_description}\n\n（leader 反馈/修改意见）{feedback}"

    print(f"[ToolExec] call_plan_agent: {task_description[:200]}")

    if llm_service is None:
        return {"result": None, "error": "LLM 服务未配置，无法执行计划子代理任务"}

    workspace_id = None
    session_id = None
    parent_chain_messages = []
    current_conversation_messages = []
    settings_service = None
    if message_context:
        workspace_id = message_context.get("workspace_id")
        session_id = message_context.get("session_id")
        parent_chain_messages = message_context.get("parent_chain_messages") or []
        current_conversation_messages = message_context.get("current_conversation_messages") or []
        settings_service = message_context.get("settings_service")

    if not workspace_id:
        return {"result": None, "error": "缺少 workspace_id，无法切换到计划 Agent Graph"}

    subagent_timeout = _get_subagent_timeout(settings_service)
    try:
        from ..agent_graphs import run_agent_graph
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                run_agent_graph,
                "plan_agent",
                task_description,
                workspace_id,
                llm_service,
                token_callback,
                "accumulate",
                3,
                settings_service,
                message_context,
                parent_chain_messages,
                current_conversation_messages,
                False,
            )
            try:
                outcome = future.result(timeout=subagent_timeout)
            except FutureTimeoutError:
                future.cancel()
                outcome = {
                    "kind": "graph",
                    "status": "failed",
                    "payload": None,
                    "exit_info": {
                        "code": "subgraph_timeout",
                        "message": f"plan_agent 子图执行超时（{subagent_timeout}秒）",
                        "details": {"agent_type": "plan_agent"},
                    },
                }

        if outcome.get("status") == "failed":
            exit_info = outcome.get("exit_info") or {}
            error_msg = exit_info.get("message") or exit_info.get("code") or "计划子代理执行失败"
            return {"result": None, "error": error_msg, "outcome": outcome}

        plan_content = outcome.get("payload") or ""
        if not plan_content:
            return {"result": None, "error": "计划子代理未返回计划内容", "outcome": outcome}

        # 写入 plan.md；写入失败必须作为工具失败返回，不能伪报成功。
        try:
            from service.agent_service.service.plan_file_service import plan_file_service
            if not session_id:
                from singleton import get_workspace_service
                workspace_info = get_workspace_service().get_workspace_info(workspace_id)
                session_id = workspace_info.get("session_id", "default") if workspace_info else "default"
            create_result = plan_file_service.create_plan(
                session_id=str(session_id),
                workspace_id=workspace_id,
                plan_content=plan_content,
            )
            if not create_result.get("success"):
                raise RuntimeError(create_result.get("error") or "计划文件创建失败")
        except Exception as e:
            print(f"[ToolExec] call_plan_agent 写入 plan.md 失败: {e}")
            return {
                "result": None,
                "error": f"计划文件写入失败: {e}",
                "plan_written": False,
                "outcome": outcome,
            }

        plan_written = True
        print(f"[ToolExec] call_plan_agent 完成 (plan_written={plan_written})")
        return {
            "result": plan_content,
            "error": None,
            "plan_written": plan_written,
            "outcome": outcome,
        }
    except Exception as e:
        print(f"[ToolExec] call_plan_agent 失败: {e}")
        return {"result": None, "error": f"计划子代理执行失败: {str(e)}"}


def _execute_call_prediction_agent(tool_args: dict, llm_service=None, token_callback=None, message_context: dict = None) -> dict:
    """执行 call_prediction_agent 工具 - 切换到预测 Agent Graph"""
    import datetime
    
    task_description = tool_args.get("task_description")
    if not task_description:
        return {"result": None, "error": "缺少 task_description 参数"}

    print(f"[ToolExec] call_prediction_agent: {task_description}")

    if llm_service is None:
        return {"result": None, "error": "LLM 服务未配置，无法执行子代理任务"}

    workspace_id = None
    parent_chain_messages = []
    current_conversation_messages = []
    settings_service = None
    if message_context:
        workspace_id = message_context.get("workspace_id")
        parent_chain_messages = message_context.get("parent_chain_messages") or []
        current_conversation_messages = message_context.get("current_conversation_messages") or []
        settings_service = message_context.get("settings_service")

    if not workspace_id:
        return {"result": None, "error": "缺少 workspace_id，无法切换到预测 Agent Graph"}

    try:
        from ..agent_graphs import run_agent_graph
        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
        
        with open_trace_log() as f:
            f.write(f"\n{'='*80}\n")
            f.write(f"[{timestamp}] === PREDICTION_AGENT CALL START ===\n")
            f.write(f"Task Description: {task_description}\n")
            f.write(f"Workspace ID: {workspace_id}\n")
            f.write(f"Parent Chain Messages Count: {len(parent_chain_messages)}\n")
            f.write(f"Current Conversation Messages Count: {len(current_conversation_messages)}\n")
            f.write(f"LLM Service Available: {llm_service is not None}\n")
            f.flush()

        # 直接同步调用，不再使用子线程
        _prediction_timeout = _get_subagent_timeout(settings_service)

        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
        with open_trace_log() as f:
            f.write(f"\n[{timestamp}] === PREDICTION_AGENT SYNC CALL START ===\n")
            f.write(f"Timeout: {_prediction_timeout}s\n")
            f.flush()

        try:
            # 同步串行执行，等待完成后继续
            outcome = run_agent_graph(
                "prediction_agent",
                task_description,
                workspace_id,
                llm_service,
                token_callback,
                "accumulate",
                3,
                settings_service,
                message_context,
                parent_chain_messages,
                current_conversation_messages,
                False,
            )
        except TimeoutError:
            # 超时处理
            outcome = {
                "kind": "graph",
                "status": "failed",
                "payload": None,
                "produced_user_reply": False,
                "exit_info": {
                    "code": "subgraph_timeout",
                    "message": f"prediction_agent 子图执行超时（{_prediction_timeout}秒）",
                    "details": {"agent_type": "prediction_agent", "timeout_seconds": _prediction_timeout},
                },
            }
            timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
            with open_trace_log() as f:
                f.write(f"[{timestamp}] === PREDICTION_AGENT TIMEOUT ===\n")
                f.flush()

        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')

        with open_trace_log() as f:
            f.write(f"\n[{timestamp}] === PREDICTION_AGENT SYNC CALL END ===\n")
            f.write(f"Outcome Status: {outcome.get('status')}\n")
            f.write(f"Outcome Kind: {outcome.get('kind')}\n")
            f.write(f"Payload Type: {type(outcome.get('payload')).__name__ if outcome.get('payload') is not None else 'None'}\n")
            f.write(f"Payload Length: {len(str(outcome.get('payload'))) if outcome.get('payload') else 0}\n")
            f.write(f"Payload: {str(outcome.get('payload')) if outcome.get('payload') else '(empty)'}\n")
            f.write(f"Exit Info: {outcome.get('exit_info')}\n")
            f.write(f"Final State Keys: {list(outcome.get('final_state', {}).keys()) if outcome.get('final_state') else 'N/A'}\n")

            final_state = outcome.get('final_state', {})
            f.write(f"Final State - has_tool_use: {final_state.get('has_tool_use')}\n")
            f.write(f"Final State - pending_tools: {final_state.get('pending_tools')}\n")
            f.write(f"Final State - tool_history count: {len(final_state.get('tool_history', []))}\n")
            f.write(f"Final State - final_reply: {str(final_state.get('final_reply')) if final_state.get('final_reply') else '(empty)'}\n")
            f.write(f"{'='*80}\n")
            f.flush()

        if outcome.get("status") == "failed":
            exit_info = outcome.get("exit_info") or {}
            error_msg = exit_info.get("message") or exit_info.get("code") or "子代理执行失败"
            print(f"[ToolExec] call_prediction_agent 失败: {error_msg}")
            return {"result": None, "error": error_msg, "outcome": outcome}

        result = outcome.get("payload") or ""
        print(f"[ToolExec] call_prediction_agent 完成, result length: {len(result)}")
        return {"result": result, "error": None, "outcome": outcome}

    except Exception as e:
        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
        with open_trace_log() as f:
            f.write(f"\n[{timestamp}] === PREDICTION_AGENT EXCEPTION ===\n")
            f.write(f"Exception: {type(e).__name__}: {e}\n")
            f.flush()
        print(f"[ToolExec] call_prediction_agent 失败: {e}")
        return {"result": None, "error": f"子代理执行失败: {str(e)}"}


def _execute_workspace_tool(tool_name: str, tool_args: dict, workspace_id: str, workspace_service=None) -> dict:
    """执行 workspace 相关工具"""
    console.section(f"Workspace 工具: {tool_name}")

    if workspace_service is None:
        from singleton import get_workspace_service
        workspace_service = get_workspace_service()

    if tool_name == "list_workspace_files":
        return _execute_list_workspace_files(workspace_id, workspace_service)
    elif tool_name == "get_workspace_info":
        return _execute_get_workspace_info(workspace_id, workspace_service)
    elif tool_name == "search_files":
        return _execute_search_files(tool_args, workspace_id, workspace_service)
    else:
        return {"result": None, "error": f"未知的 workspace 工具: {tool_name}"}


def _execute_list_workspace_files(workspace_id: str, workspace_service) -> dict:
    """列出工作区文件"""
    console.info(f"列出工作区文件: {workspace_id}")
    
    success, files, error_msg = workspace_service.list_files(workspace_id)
    
    if not success:
        console.error(f"列出文件失败: {error_msg}")
        return {"result": None, "error": error_msg}
    
    if not files:
        console.success("工作区为空")
        return {"result": "工作区为空，暂无文件", "error": None}
    
    result_lines = ["工作区文件列表：\n"]
    for f in files:
        icon = "📁" if f["is_dir"] else "📄"
        size_str = "" if f["is_dir"] else f" ({_format_file_size(f['size'])})"
        result_lines.append(f"  {icon} {f['path']}{size_str}")
    
    result = "\n".join(result_lines)
    console.success(f"找到 {len(files)} 个文件/目录")
    return {"result": result, "error": None}


def _execute_get_workspace_info(workspace_id: str, workspace_service) -> dict:
    """获取工作区信息"""
    console.info(f"获取工作区信息: {workspace_id}")
    
    info = workspace_service.get_workspace_info(workspace_id)
    if not info:
        console.error(f"工作区不存在: {workspace_id}")
        return {"result": None, "error": f"工作区不存在: {workspace_id}"}
    
    workspace_dir = workspace_service.get_workspace_dir(workspace_id)
    
    result_lines = [
        "工作区信息：",
        f"  ID: {info.get('id')}",
        f"  会话ID: {info.get('session_id')}",
        f"  状态: {info.get('status')}",
        f"  路径: {workspace_dir}",
    ]
    
    if workspace_dir and os.path.exists(workspace_dir):
        total_size = 0
        file_count = 0
        dir_count = 0
        for root, dirs, files in os.walk(workspace_dir):
            dir_count += len(dirs)
            for f in files:
                file_count += 1
                total_size += os.path.getsize(os.path.join(root, f))
        result_lines.extend([
            f"  文件数: {file_count}",
            f"  目录数: {dir_count}",
            f"  总大小: {_format_file_size(total_size)}",
        ])
    
    result = "\n".join(result_lines)
    console.success("获取工作区信息成功")
    return {"result": result, "error": None}


def _execute_search_files(tool_args: dict, workspace_id: str, workspace_service) -> dict:
    """在工作区内搜索文件"""
    pattern = tool_args.get("pattern", "*")
    console.info(f"搜索文件: pattern={pattern}, workspace={workspace_id}")
    
    workspace_dir = workspace_service.get_workspace_dir(workspace_id)
    if not workspace_dir:
        console.error(f"工作区不存在: {workspace_id}")
        return {"result": None, "error": f"工作区不存在: {workspace_id}"}
    
    if not os.path.exists(workspace_dir):
        console.success("工作区目录不存在，无文件")
        return {"result": "工作区为空", "error": None}
    
    matches = []
    for root, dirs, files in os.walk(workspace_dir):
        for filename in files:
            if fnmatch.fnmatch(filename.lower(), pattern.lower()):
                full_path = os.path.join(root, filename)
                rel_path = os.path.relpath(full_path, workspace_dir)
                matches.append({
                    "name": filename,
                    "path": rel_path.replace("\\", "/"),
                    "size": os.path.getsize(full_path),
                })
        for dirname in dirs:
            if fnmatch.fnmatch(dirname.lower(), pattern.lower()):
                full_path = os.path.join(root, dirname)
                rel_path = os.path.relpath(full_path, workspace_dir)
                matches.append({
                    "name": dirname,
                    "path": rel_path.replace("\\", "/"),
                    "is_dir": True,
                })
    
    if not matches:
        console.success(f"未找到匹配 '{pattern}' 的文件")
        return {"result": f"未找到匹配 '{pattern}' 的文件", "error": None}
    
    result_lines = [f"找到 {len(matches)} 个匹配 '{pattern}' 的结果：\n"]
    for m in matches:
        icon = "📁" if m.get("is_dir") else "📄"
        size_str = "" if m.get("is_dir") else f" ({_format_file_size(m['size'])})"
        result_lines.append(f"  {icon} {m['path']}{size_str}")
    
    result = "\n".join(result_lines)
    console.success(f"找到 {len(matches)} 个匹配项")
    return {"result": result, "error": None}


def _format_file_size(size: int) -> str:
    """格式化文件大小"""
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def check_doom_loop(state: ToolExecutionState) -> dict:
    """DoomLoop 检测"""
    print("[ToolExec] DoomLoop 检测...")
    
    tool_name = state["tool_name"]
    tool_args = state["tool_args"]
    previous_calls = state.get("previous_calls", [])
    
    duplicate_count = 0
    for call in previous_calls:
        if call.get("tool_name") == tool_name and call.get("args") == tool_args:
            duplicate_count += 1
    
    if duplicate_count >= 3:
        print("[ToolExec] 检测到 DoomLoop!")
        return {"doom_loop_detected": True, "error": "DoomLoop detected"}
    
    print("[ToolExec] DoomLoop 检测通过")
    return {"doom_loop_detected": False}


def create_tool_execution_subgraph(workspace_service=None, llm_service=None, token_callback: Optional[Callable[[str], None]] = None, settings_service=None, message_context: dict = None):
    """创建工具执行子图"""
    graph = StateGraph(ToolExecutionState)
    
    def check_permission_node(state: ToolExecutionState) -> dict:
        return check_permission(state, workspace_service, settings_service)
    
    def execute_tool_node(state: ToolExecutionState) -> dict:
        return execute_tool(state, workspace_service, llm_service, token_callback, message_context)
    
    def deny_execution_node(state: ToolExecutionState) -> dict:
        return deny_execution(state, message_context)
    
    def doom_loop_check_node(state: ToolExecutionState) -> dict:
        result = check_doom_loop(state)
        if result.get("doom_loop_detected"):
            if message_context:
                send_message = message_context.get("send_message")
                if send_message:
                    send_message("DoomLoop detected: repeated tool calls", SegmentType.ERROR, {"source": "doom_loop"})
        return result
    
    graph.add_node("check_permission", check_permission_node)
    graph.add_node("ask_user", ask_user)
    graph.add_node("deny", deny_execution_node)
    graph.add_node("execute", execute_tool_node)
    graph.add_node("doom_loop_check", doom_loop_check_node)
    
    graph.set_entry_point("check_permission")
    
    graph.add_conditional_edges(
        "check_permission",
        route_by_permission,
        {"allow": "execute", "ask": "ask_user", "deny": "deny"}
    )
    
    graph.add_edge("ask_user", "execute")
    graph.add_edge("execute", "doom_loop_check")
    graph.add_edge("doom_loop_check", END)
    graph.add_edge("deny", END)
    
    return graph.compile()


def run_tool_execution(
    tool_name: str,
    tool_args: dict,
    workspace_id: str,
    previous_calls: List[ToolCall] = None,
    workspace_service=None,
    llm_service=None,
    token_callback: Optional[Callable[[str], None]] = None,
    task_description: str = "",
    previous_results: List[str] = None,
    agent_type: str = "director_agent",
    settings_service=None,
    message_context: dict = None,
    auto_approve: bool = False,
) -> dict:
    """
    运行工具执行子图

    Args:
        tool_name: 工具名称
        tool_args: 工具参数
        workspace_id: 工作区ID
        previous_calls: 之前的工具调用记录
        workspace_service: 工作区服务实例
        llm_service: LLM 服务实例
        token_callback: 流式输出回调
        task_description: 任务描述（用于思考工具）
        previous_results: 之前任务的执行结果（短期记忆）
        agent_type: Agent 类型
        settings_service: 设置服务实例
        message_context: 消息上下文，包含 send_message 等方法

    Returns:
        执行结果
    """
    print("\n" + "="*60)
    print("[Subgraph] 工具执行子图启动")
    print("="*60)

    initial_state: ToolExecutionState = {
        "tool_name": tool_name,
        "tool_args": tool_args,
        "workspace_id": workspace_id,
        "permission": "pending",
        "result": None,
        "error": None,
        "doom_loop_detected": False,
        "previous_calls": previous_calls or [],
        "task_description": task_description,
        "previous_results": previous_results or [],
        "agent_type": agent_type,
        "auto_approve": auto_approve,
    }

    graph = create_tool_execution_subgraph(workspace_service, llm_service, token_callback, settings_service, message_context)

    if tool_name in SPECIAL_TOOLS:
        timeout_seconds = settings_service.get("agent:special_tool_timeout_seconds") if settings_service else SPECIAL_TOOL_TIMEOUT_SECONDS
    else:
        timeout_seconds = settings_service.get("agent:tool_timeout_seconds") if settings_service else TOOL_EXECUTION_TIMEOUT_SECONDS

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(graph.invoke, initial_state)
            result = future.result(timeout=timeout_seconds)
    except FutureTimeoutError:
        timeout_error = f"工具 {tool_name} 执行超时（{timeout_seconds}s）"
        console.error(timeout_error)
        result = _build_tool_failure_result(
            tool_name,
            timeout_error,
            message_context=message_context,
            conversation_id=message_context.get("conversation_id") if message_context else None,
            task_description=task_description,
            tool_args=tool_args,
        )
    except Exception as exc:
        error_msg = f"工具 {tool_name} 执行异常: {exc}"
        console.error(error_msg)
        result = _build_tool_failure_result(
            tool_name,
            error_msg,
            message_context=message_context,
            conversation_id=message_context.get("conversation_id") if message_context else None,
            task_description=task_description,
            tool_args=tool_args,
        )

    print("="*60)
    print("[Subgraph] 工具执行子图完成")
    print("="*60)

    return result
