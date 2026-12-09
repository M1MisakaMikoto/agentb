# Upstream Tools MCP Configuration

The upstream MCP server reads its business configuration from the same
`setting.json` used by AgentB. It does not use a separate `config.json`.

Configuration path:

```json
{
  "agent_tools": {
    "mcp": {
      "upstream_tools": {
        "url": "http://agentb-mcp-upstream-tools:8181/mcp",
        "timeout_seconds": 60,
        "probe_timeout_seconds": 5,
        "upstreams": {
          "facility_report": {
            "api_url": "http://127.0.0.1:8001",
            "timeout_seconds": 30
          },
          "dailypatrol": {
            "api_url": "http://127.0.0.1:8002",
            "timeout_seconds": 30,
            "secret_key": "replace-with-the-real-upstream-key"
          },
          "ai_judgment": {
            "api_url": "http://127.0.0.1:8080",
            "timeout_seconds": 30
          }
        }
      }
    }
  }
}
```

The deployed file is selected with:

```text
AGENTB_SETTING_FILE
```

Both the AgentB backend and the MCP server mount the same file read-only.
Upstream URLs, timeouts and the daily-patrol secret are not read from
environment variables.

The real `setting.json` must not be committed to Git.
