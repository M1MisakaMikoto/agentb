# AgentB 黑盒测试 Linux 运行手册

本文适用于在部署 AgentB 的同一台 Linux Docker 主机上运行生产前黑盒门禁。
测试程序只调用部署服务的 HTTP/SSE 接口，同时只读挂载 AgentB 日志目录，用来收集对应的
`llm_decision_trace`。

## 1. 产物内容

每次运行都会保留：

- HTTP 请求、响应头、结构化请求体、耗时和实例 ID
- SSE 连接、重连、原始帧、解析后事件、工具调用和工具结果
- `actions.ndjson` 顺序动作时间线
- 每个用例的 `case.log` 和独立 `actions.ndjson`
- 与用例 marker 对应的 `llm_decision_trace`
- JUnit、HTML、JSON 汇总和业务资源 ID
- 全量文件 SHA256 和自动生成的 `.tar.gz`

LLM trace 中可能包含完整系统提示、用户输入、模型响应和工具参数。运行产物应按敏感内部资料管理。

## 2. 目录

在仓库根目录执行以下命令：

```bash
cd /path/to/agentb
```

构建镜像：

```bash
docker build \
  -f blackbox/Dockerfile \
  -t agentb-blackbox:local \
  .
```

如果服务器无法访问 Docker Hub，可以通过构建参数替换 Python 基础镜像：

```bash
docker build \
  --build-arg PYTHON_IMAGE=swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/library/python:3.12-slim \
  --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple \
  -f blackbox/Dockerfile \
  -t agentb-blackbox:local \
  .
```

## 3. 确认部署网络

如果 AgentB 通过 Docker Compose 部署，先查看项目：

```bash
docker compose ls
```

再查看后端容器所在网络：

```bash
docker inspect agentb-1 \
  --format '{{range $name, $_ := .NetworkSettings.Networks}}{{println $name}}{{end}}'
```

常见网络名为 `<compose项目名>_default`，例如：

```bash
docker network ls | grep agentb
```

本手册后续以 `agentb-dev_default` 为例。

## 4. 确认 AgentB 日志卷

查看后端容器挂载：

```bash
docker inspect agentb-1 \
  --format '{{range .Mounts}}{{println .Type .Name .Source .Destination}}{{end}}'
```

应能看到挂载到 `/app/logs` 的目录或 volume，例如：

```text
volume agentb-dev_agentb-logs /var/lib/docker/volumes/... /app/logs
```

`llm_decision_trace` 默认位于：

```text
/app/logs/llm_decision_trace
```

测试容器会将其只读挂载到：

```text
/agentb-logs
```

因此 trace 根目录为：

```text
/agentb-logs/llm_decision_trace
```

如果部署自定义了 `LLM_TRACE_LOG_ROOT`，运行时同步设置
`AGENTB_BLACKBOX_TRACE_ROOT`。

## 5. 准备测试身份

测试用户必须同时满足：

1. 存在于 AgentB 用户体系。
2. 存在于 SQL 业务权限体系 `BTManager.TO_Org_User`。
3. 有对应租户/区域，能执行 RAG 写操作。
4. 具备 MCP 业务工具权限。

示例：

```bash
export AGENTB_BLACKBOX_USER_ID=1
export AGENTB_BLACKBOX_TENANT_ID=1
```

不要使用只存在于 AgentB 本地用户表、但不存在于业务权限库的临时 ID，否则 SQL 用例会失败。

## 6. Compose 方式运行

推荐将结果直接绑定到 Linux 主机目录，方便取包：

```bash
export AGENTB_BLACKBOX_RESULTS_HOST_DIR="$PWD/blackbox-results"
mkdir -p "$AGENTB_BLACKBOX_RESULTS_HOST_DIR"

export AGENTB_BLACKBOX_USER_ID=1
export AGENTB_BLACKBOX_TENANT_ID=1
export AGENTB_BLACKBOX_BASE_URL=http://agentb-router:8080/api
export AGENTB_BLACKBOX_TRACE_ROOT=/agentb-logs/llm_decision_trace
export AGENTB_BLACKBOX_REQUIRE_TRACES=1

docker compose \
  --env-file .env.compose \
  --profile blackbox \
  -f compose.yml \
  -f compose.standalone.yml \
  -f compose.blackbox.yml \
  run --rm agentb-blackbox -m p0
```

如果使用平台外置网络部署，将 `compose.standalone.yml` 替换为实际使用的
`compose.platform.yml`。

`compose.blackbox.yml` 会：

- 将结果写入 `AGENTB_BLACKBOX_RESULTS_HOST_DIR`
- 将同一 Compose 项目的 `agentb-logs` 只读挂载到 `/agentb-logs`
- 在测试结束后自动收集 trace、生成清单、校验文件和压缩包

## 7. Docker run 方式运行

适用于不使用 Compose 的部署：

```bash
export AGENTB_BLACKBOX_NETWORK=agentb-dev_default
export AGENTB_BLACKBOX_LOG_VOLUME=agentb-dev_agentb-logs
export AGENTB_BLACKBOX_RESULTS_HOST_DIR="$PWD/blackbox-results"

mkdir -p "$AGENTB_BLACKBOX_RESULTS_HOST_DIR"

docker run --rm \
  --name agentb-blackbox-run \
  --network "$AGENTB_BLACKBOX_NETWORK" \
  -e AGENTB_BLACKBOX_BASE_URL=http://agentb-router:8080/api \
  -e AGENTB_BLACKBOX_USER_ID=1 \
  -e AGENTB_BLACKBOX_TENANT_ID=1 \
  -e AGENTB_BLACKBOX_REQUIRE_MCP=1 \
  -e AGENTB_BLACKBOX_REQUIRE_TRACES=1 \
  -e AGENTB_BLACKBOX_TRACE_ROOT=/agentb-logs/llm_decision_trace \
  -v "$AGENTB_BLACKBOX_RESULTS_HOST_DIR:/results" \
  -v "$AGENTB_BLACKBOX_LOG_VOLUME:/agentb-logs:ro" \
  agentb-blackbox:local -m p0
```

如果 `/app/logs` 使用 host bind mount，将最后的 volume 挂载替换成实际目录：

```bash
-v /srv/agentb/logs:/agentb-logs:ro
```

## 8. 选择测试范围

完整生产门禁：

```bash
agentb-blackbox:local -m p0
```

只运行部署、鉴权、SSE、工作区、SQL：

```bash
agentb-blackbox:local -m p0 \
  -k "not monitor_alert_decision_chain and not rag_ingestion_and_agent_search"
```

只运行完整业务链路：

```bash
agentb-blackbox:local -m full
```

只运行单例：

```bash
agentb-blackbox:local \
  tests/test_deployment.py::test_session_affinity_headers -vv
```

## 9. 测试产物位置

在 Linux 主机上：

```text
$AGENTB_BLACKBOX_RESULTS_HOST_DIR/
  <run_id>/
  <run_id>.tar.gz
  <run_id>.tar.gz.sha256
  <run_id>.archive.json
```

容器内：

```text
/results/<run_id>/
/results/<run_id>.tar.gz
/results/<run_id>.tar.gz.sha256
```

查看最后运行的目录：

```bash
LATEST_RUN="$(find "$AGENTB_BLACKBOX_RESULTS_HOST_DIR" \
  -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort | tail -1)"
echo "$AGENTB_BLACKBOX_RESULTS_HOST_DIR/$LATEST_RUN"
```

校验压缩包：

```bash
cd "$AGENTB_BLACKBOX_RESULTS_HOST_DIR"
sha256sum -c <run_id>.tar.gz.sha256
```

## 10. 重点阅读文件

建议按以下顺序排查：

1. `summary.json`：总体结果和 gate 状态。
2. `report.html`：可视化汇总。
3. `actions.ndjson`：全运行动作时间线。
4. `runner.log`：顺序运行日志。
5. `cases/<case>/actions.ndjson`：单用例动作。
6. `cases/<case>/requests.ndjson`：请求与响应。
7. `cases/<case>/stream.ndjson`：SSE 全过程。
8. `llm_decision_trace/index.json`：trace 匹配结果。
9. `llm_decision_trace/matched/`：与用例 marker 对应的决策片段。
10. `llm_decision_trace/source/`：命中的完整 trace 源文件。

## 11. trace 匹配规则

每个触发 LLM 的 prompt 会自动带唯一标记：

```text
[AGENTB_BLACKBOX_TRACE run_id=<run_id> case=<case>]
```

测试结束后，程序扫描测试时间窗口内的 AgentB trace 文件，只保留包含当前
`run_id` 的文件，并提取包含具体 case marker 的上下文。

如果测试产生过 LLM 对话但 `llm_decision_trace/index.json` 为：

- `captured`：全部对话用例均找到 trace。
- `partial`：部分用例缺失。
- `missing`：没有找到 trace。
- `unavailable`：没有挂载 trace 根目录。

默认 `AGENTB_BLACKBOX_REQUIRE_TRACES=1`，以上除 `captured` 和
`not_required` 外的状态都会使最终门禁失败。

RAG 默认还要求 `rag_search` 真正召回上传的 token。若测试环境使用
`AGENTB_EMBEDDING_DISABLED=1` 和 zero vector，仅验证入库/队列/工具链路时，
可显式设置：

```bash
AGENTB_BLACKBOX_REQUIRE_RAG_RESULTS=0
```

正式生产验收必须保持为 `1`。

## 12. 退出码

- `0`：测试和 trace 门禁通过，压缩包生成成功。
- `1`：pytest 存在失败用例。
- `3`：测试本身通过，但 trace 门禁失败或最终 gate 失败。
- `4`：结果归档或压缩包生成失败。

即使 pytest 失败，程序仍会收集 trace、生成清单和压缩包。

## 13. 数据保留

测试不会调用删除会话、删除文件、删除知识库或删除业务上游记录的接口。

以下数据被保留供下游复核：

- 会话、对话和工作区
- 上传及生成的 DOCX/文件
- RAG 知识库、文档、入库任务
- MCP 业务上游收到的请求
- 黑盒请求、SSE、action 和 trace

不要使用 `docker compose down -v` 清理测试环境。
