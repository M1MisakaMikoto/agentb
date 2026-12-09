"""Upstream MCP tool configuration loaded from the shared setting.json."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict


SETTING_FILE_ENV = "AGENTB_SETTING_FILE"
# Backward-compatible import name for tests and external callers.
CONFIG_FILE_ENV = SETTING_FILE_ENV
DEFAULT_SETTING_FILE = Path(__file__).resolve().parents[3] / "setting.json"
UPSTREAM_SETTINGS_PATH = (
    "agent_tools",
    "mcp",
    "upstream_tools",
    "upstreams",
)

TOOL_SECTIONS: Dict[str, str] = {
    "submit_facility_report": "facility_report",
    "submit_facility_forecast": "facility_report",
    "submit_dailypatrol_record": "dailypatrol",
    "submit_ai_judgment_issue": "ai_judgment",
}

_REQUIRED_FIELDS: Dict[str, tuple[str, ...]] = {
    "facility_report": ("api_url", "timeout_seconds"),
    "dailypatrol": ("api_url", "timeout_seconds", "secret_key"),
    "ai_judgment": ("api_url", "timeout_seconds"),
}


def setting_file_path() -> Path:
    configured = os.getenv(SETTING_FILE_ENV)
    if configured:
        return Path(configured).expanduser()
    return DEFAULT_SETTING_FILE


def _nested_mapping(data: Any, path: tuple[str, ...]) -> Dict[str, Any]:
    node = data
    walked: list[str] = []
    for key in path:
        walked.append(key)
        if not isinstance(node, dict) or key not in node:
            raise ValueError(f"配置缺少字段: {'.'.join(walked)}")
        node = node[key]
    if not isinstance(node, dict):
        raise ValueError(f"配置字段必须是对象: {'.'.join(path)}")
    return node


def _validate_secret(section: str, value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"配置段 {section} 缺少字段：secret_key")
    if value.startswith("REPLACE_ME"):
        raise ValueError(
            f"配置段 {section}.secret_key 仍是占位符，请在 setting.json 中填写真实密钥"
        )


def load_config() -> Dict[str, Any]:
    """Load and validate upstream settings from the deployed setting.json."""
    path = setting_file_path()
    if not path.is_file():
        raise FileNotFoundError(
            f"配置文件不存在：{path}（可通过环境变量 {SETTING_FILE_ENV} 指定）"
        )

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"配置文件不是合法 JSON：{path}: {exc}") from exc

    upstreams = _nested_mapping(data, UPSTREAM_SETTINGS_PATH)
    normalized: Dict[str, Dict[str, Any]] = {}
    for section_name, required in _REQUIRED_FIELDS.items():
        section = upstreams.get(section_name)
        if not isinstance(section, dict):
            raise ValueError(
                f"配置缺少段：{'.'.join(UPSTREAM_SETTINGS_PATH)}.{section_name}"
            )
        missing = [field for field in required if section.get(field) in (None, "")]
        if missing:
            raise ValueError(
                f"配置段 {section_name} 缺少字段：{', '.join(missing)}"
            )
        timeout = section["timeout_seconds"]
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError(f"配置段 {section_name}.timeout_seconds 必须是正数")
        api_url = str(section["api_url"]).strip()
        if not api_url.startswith(("http://", "https://")):
            raise ValueError(f"配置段 {section_name}.api_url 必须是 HTTP(S) 地址")
        normalized[section_name] = {
            **section,
            "api_url": api_url.rstrip("/"),
            "timeout_seconds": int(timeout),
        }

    _validate_secret("dailypatrol", normalized["dailypatrol"]["secret_key"])
    return normalized


def tool_config(tool_name: str) -> Dict[str, Any]:
    section_name = TOOL_SECTIONS.get(tool_name)
    if section_name is None:
        raise KeyError(f"未知的上游工具：{tool_name}")
    return load_config()[section_name]
