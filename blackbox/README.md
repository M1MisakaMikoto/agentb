# AgentB Blackbox Production Gate

This runner is an independent Linux Docker client. It does not import AgentB
business modules and communicates only through deployed HTTP/SSE endpoints.

For the complete Linux deployment procedure, trace collection requirements,
artifact locations and exit codes, see:

- [`RUNBOOK_LINUX.md`](RUNBOOK_LINUX.md)

## Required configuration

| Variable | Meaning |
|---|---|
| `AGENTB_BLACKBOX_BASE_URL` | API base URL including `/api` |
| `AGENTB_BLACKBOX_USER_ID` | dedicated downstream-review test user |
| `AGENTB_BLACKBOX_TENANT_ID` | tenant/region used by the test user |
| `AGENTB_BLACKBOX_ALERT_PROMPT` | optional production-equivalent alert task |
| `AGENTB_BLACKBOX_TRACE_ROOT` | mounted AgentB `llm_decision_trace` directory |
| `AGENTB_BLACKBOX_REQUIRE_TRACES` | fail the gate when required traces are missing |
| `AGENTB_BLACKBOX_REQUIRE_RAG_RESULTS` | require RAG search to return the ingested token (`0` only for dummy-embedding smoke tests) |

All sessions, conversations, workspaces, files, RAG documents and upstream
business records are intentionally retained. No test cleanup or delete call is
performed.

## Run with Docker Compose

Choose the deployment topology exactly as it is deployed, then add the blackbox
override:

```bash
export AGENTB_BLACKBOX_USER_ID=900001
export AGENTB_BLACKBOX_TENANT_ID=1
export AGENTB_BLACKBOX_BASE_URL=http://agentb-router:8080/api

docker compose \
  --env-file .env.compose \
  --profile blackbox \
  -f compose.yml \
  -f compose.platform.yml \
  -f compose.blackbox.yml \
  run --rm agentb-blackbox
```

The runner attaches to the deployment's `default` network. It does not publish
a host port and does not require the repository Python environment.

## Run without Compose networking

```bash
docker build -f blackbox/Dockerfile -t agentb-blackbox:local .
docker run --rm \
  --network agentb_default \
  -e AGENTB_BLACKBOX_BASE_URL=http://agentb-router:8080/api \
  -e AGENTB_BLACKBOX_USER_ID=900001 \
  -e AGENTB_BLACKBOX_TENANT_ID=1 \
  -e AGENTB_BLACKBOX_TRACE_ROOT=/agentb-logs/llm_decision_trace \
  -v "$PWD/blackbox-results:/results" \
  -v agentb-logs:/agentb-logs:ro \
  agentb-blackbox:local
```

## Results

Every run writes to:

```text
/results/<run_id>/
  environment.json
  junit.xml
  report.html
  summary.json
  run_manifest.json
  runner.log
  actions.ndjson
  artifact_manifest.json
  sha256sums.txt
  results_readme.md
  llm_decision_trace/
  cases/
    <case>/
      case.log
      actions.ndjson
      requests.ndjson
      stream.ndjson
      artifacts/
```

After pytest completes, the runner also writes:

```text
/results/<run_id>.tar.gz
/results/<run_id>.tar.gz.sha256
/results/<run_id>.archive.json
```

`run_manifest.json` records retained session, conversation, workspace, RAG and
file identifiers for downstream review.

## Test selection

The default compose command runs all `p0` release-blocking cases. Long
production-equivalence cases are additionally marked `full`.

```bash
# All release-blocking cases (default)
docker compose --profile blackbox ... run --rm agentb-blackbox -m p0

# Only all full-flow cases
docker compose --profile blackbox ... run --rm agentb-blackbox -m full
```

The suite deliberately has no cleanup fixture and never calls AgentB delete
endpoints.
