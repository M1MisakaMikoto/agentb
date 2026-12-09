import sys
from pathlib import Path


BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from service.agent_service.tools.document_tools import execute_document  # noqa: E402


class _WorkspaceService:
    def resolve_path(self, workspace_id, requested):
        workspace = Path("/tmp/workspace")
        candidate = Path(requested)
        if requested.startswith("/") or candidate.is_absolute():
            return False, f"路径越界: {requested}"
        return True, str(workspace / requested)


def test_document_resolves_relative_path_into_workspace():
    result = execute_document(
        {"operation": "r", "file_path": "missing.docx"},
        message_context={
            "workspace_id": "ws-1",
            "workspace_service": _WorkspaceService(),
        },
    )

    expected = str(Path("/tmp/workspace") / "missing.docx")
    assert result["error"] == f"文件不存在: {expected}"


def test_document_rejects_absolute_path_outside_workspace():
    result = execute_document(
        {"operation": "w", "file_path": "/app/WorkBranch/outside.docx", "content": "x"},
        message_context={
            "workspace_id": "ws-1",
            "workspace_service": _WorkspaceService(),
        },
    )

    assert result["error"] == "路径越界: /app/WorkBranch/outside.docx"
