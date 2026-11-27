from typing import Optional

from .registry import ToolRegistry, ToolDefinition


def _parse_kb_id(tool_args: dict) -> Optional[int]:
    """兼容 kb_id（单值）和旧的 kb_ids（列表）两种参数名。"""
    kb_id_raw = tool_args.get("kb_id")
    if kb_id_raw in (None, ""):
        kb_ids_raw = tool_args.get("kb_ids")
        if isinstance(kb_ids_raw, (list, tuple)):
            kb_id_raw = kb_ids_raw[0] if kb_ids_raw else None
        else:
            kb_id_raw = kb_ids_raw
    if kb_id_raw in (None, ""):
        return None
    try:
        return int(kb_id_raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"kb_id 需为整数：{kb_id_raw!r}") from exc


def execute_rag_search(tool_args: dict) -> dict:
    """执行 rag_search 工具，直接调用 RAG service 层完成知识库语义检索。"""
    query = tool_args.get("query")
    if not query:
        return {"result": None, "error": "缺少 query 参数"}

    try:
        top_k = int(tool_args.get("top_k", 5) or 5)
    except (TypeError, ValueError):
        return {"result": None, "error": "top_k 需为整数"}
    try:
        min_score = float(tool_args.get("min_score", 0.0) or 0.0)
    except (TypeError, ValueError):
        return {"result": None, "error": "min_score 需为 0~1 的数字"}
    try:
        kb_id = _parse_kb_id(tool_args)
    except ValueError as exc:
        return {"result": None, "error": str(exc)}

    try:
        from rag.service.RAG_service import RAG_service
        from rag.tool_schema import RAGSearchRequest

        request = RAGSearchRequest(
            query=query,
            kb_id=kb_id,
            top_k=top_k,
            min_score=min_score,
        )

        service = RAG_service()
        try:
            response = service.rag_search(request)
        finally:
            service.close()

        if response.error:
            return {"result": None, "error": response.error.message}

        chunks = response.items or []
        if not chunks:
            return {"result": "知识库中未找到相关内容。", "error": None}

        lines = [f"知识库检索结果（查询：{query}，命中 {len(chunks)} 条）：\n"]
        for i, chunk in enumerate(chunks, 1):
            source = getattr(chunk, "source", "") or ""
            score = getattr(chunk, "score", None)
            text = getattr(chunk, "text", "") or ""
            score_str = f"  相关度：{score:.4f}" if score is not None else ""
            lines.append(f"{i}. [{source}]{score_str}")
            lines.append(f"   {text}\n")

        return {"result": "\n".join(lines), "error": None}

    except ImportError as e:
        return {"result": None, "error": f"RAG 模块未加载：{e}"}
    except Exception as e:
        return {"result": None, "error": f"知识库检索失败：{e}"}


RAG_TOOLS = {"rag_search"}


def register_rag_tools() -> None:
    """注册 RAG 相关工具到 ToolRegistry。"""
    ToolRegistry.register(
        ToolDefinition(
            name="rag_search",
            description="在知识库中进行语义检索，返回与查询最相关的文档片段",
            params="query(必填), kb_id(知识库ID，可选), top_k(返回条数，默认5), min_score(最低相关度，默认0.0)",
            category="rag",
            executor=execute_rag_search,
        )
    )
