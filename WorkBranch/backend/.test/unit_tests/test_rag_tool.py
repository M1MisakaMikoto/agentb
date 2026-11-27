"""rag_search 工具适配层单元测试：结果字段、kb_id 透传、错误分支。"""

import sys
import types

import pytest

from service.agent_service.tools import rag_tool


class _FakeRequest:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


class _FakeError:
    def __init__(self, message):
        self.message = message


class _FakeChunk:
    def __init__(self):
        self.source = "a.pdf"
        self.score = 0.9
        self.text = "content"


class _FakeResponse:
    def __init__(self, items=None, error=None):
        self.items = items if items is not None else [_FakeChunk()]
        self.error = error


@pytest.fixture
def fake_rag(monkeypatch):
    calls = {"requests": [], "responses": [], "items": None, "error": None}

    class _FakeService:
        def rag_search(self, request):
            calls["requests"].append(request)
            response = _FakeResponse(items=calls["items"], error=calls["error"])
            calls["responses"].append(response)
            return response

        def close(self):
            pass

    rag = types.ModuleType("rag")
    rag.__path__ = []
    service = types.ModuleType("rag.service")
    service.__path__ = []
    rag_service = types.ModuleType("rag.service.RAG_service")
    rag_service.RAG_service = _FakeService
    schema = types.ModuleType("rag.tool_schema")
    schema.RAGSearchRequest = _FakeRequest

    rag.service = service
    service.RAG_service = rag_service
    rag.tool_schema = schema

    monkeypatch.setitem(sys.modules, "rag", rag)
    monkeypatch.setitem(sys.modules, "rag.service", service)
    monkeypatch.setitem(sys.modules, "rag.service.RAG_service", rag_service)
    monkeypatch.setitem(sys.modules, "rag.tool_schema", schema)
    return calls


def test_uses_items_field_and_forwards_kb_id(fake_rag):
    result = rag_tool.execute_rag_search({"query": "桥", "kb_id": 7, "top_k": 3})

    assert result["error"] is None
    assert "命中 1 条" in result["result"]
    request = fake_rag["requests"][0]
    assert request.kb_id == 7
    assert request.top_k == 3


def test_accepts_legacy_kb_ids_list(fake_rag):
    result = rag_tool.execute_rag_search({"query": "桥", "kb_ids": [7]})

    assert result["error"] is None
    assert fake_rag["requests"][0].kb_id == 7


def test_empty_items_returns_not_found(fake_rag):
    fake_rag["items"] = []

    result = rag_tool.execute_rag_search({"query": "桥"})

    assert result == {"result": "知识库中未找到相关内容。", "error": None}


def test_rag_error_message_is_returned(fake_rag):
    fake_rag["error"] = _FakeError("boom")

    result = rag_tool.execute_rag_search({"query": "桥"})

    assert result == {"result": None, "error": "boom"}


def test_missing_query():
    result = rag_tool.execute_rag_search({})

    assert result == {"result": None, "error": "缺少 query 参数"}


def test_invalid_top_k():
    result = rag_tool.execute_rag_search({"query": "桥", "top_k": "abc"})

    assert result == {"result": None, "error": "top_k 需为整数"}


def test_invalid_kb_id():
    result = rag_tool.execute_rag_search({"query": "桥", "kb_id": "x"})

    assert result["error"] == "kb_id 需为整数：'x'"
