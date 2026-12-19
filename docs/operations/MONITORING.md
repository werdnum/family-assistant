# Monitoring Guide

This guide covers monitoring, logging, and observability for Family Assistant deployments.

## Overview

Effective monitoring is essential for:

- **Availability**: Ensuring the service is responsive and healthy
- **Performance**: Identifying slow queries, LLM latency, and resource constraints
- **Debugging**: Troubleshooting issues with detailed logs
- **Capacity Planning**: Understanding usage patterns and resource needs

Family Assistant provides health endpoints, structured logging, and hooks for external monitoring
systems.

______________________________________________________________________

## Health Endpoints

### GET /health

The primary health check endpoint for container orchestration and load balancers.

**Response Format**:

```json
{
  "status": "ok",
  "reason": "Telegram polling active"
}
```

**Health States**:

| Status         | HTTP Code | Description                             | Action                            |
| -------------- | --------- | --------------------------------------- | --------------------------------- |
| `ok`           | 200       | Service fully operational               | None                              |
| `healthy`      | 200       | Web service running (Telegram disabled) | None                              |
| `initializing` | 200       | Service starting up                     | Wait for initialization           |
| `unhealthy`    | 503       | Service degraded or failed              | Check logs, restart if persistent |

**Failure Scenarios**:

- **Telegram polling stopped**: The bot lost connection to Telegram API
- **Telegram Conflict error**: Another bot instance is running with the same token
- **Service initialization error**: Telegram service failed to start properly

**Kubernetes Configuration** (from `deploy/deployment.yaml`):

```yaml
livenessProbe:
  httpGet:
    path: /health
    port: 8000
  initialDelaySeconds: 15
  periodSeconds: 20
  timeoutSeconds: 5
  failureThreshold: 3
```

**Recommended Readiness Probe**:

```yaml
readinessProbe:
  httpGet:
    path: /health
    port: 8000
  initialDelaySeconds: 10
  periodSeconds: 10
  timeoutSeconds: 5
  failureThreshold: 2
```

______________________________________________________________________

## Logging

### Log Format

Logs use a standard format:

```
%(asctime)s - %(name)s - %(levelname)s - %(message)s
```

Example:

```
2025-01-10 14:30:45,123 - family_assistant.web.routers.chat_api - INFO - Processing chat request for conversation abc123
```

### Log Levels

| Level    | Usage                                           |
| -------- | ----------------------------------------------- |
| DEBUG    | Detailed diagnostic information                 |
| INFO     | Normal operational messages                     |
| WARNING  | Unexpected but handled conditions               |
| ERROR    | Errors that prevent specific operations         |
| CRITICAL | Severe errors that may require immediate action |

### Where Logs Are Written

By default, logs are written to **stdout** (standard output), making them compatible with container
logging systems like Docker, Kubernetes, and cloud logging services.

### Logging Configuration

#### Environment Variable

Set `LOGGING_CONFIG` to point to a custom logging configuration file:

```bash
LOGGING_CONFIG=/etc/family-assistant/logging.conf
```

#### Default Configuration File

The default `logging.conf` provides sensible defaults:

```ini
[loggers]
keys=root,httpx,telegram,apscheduler,caldav,task_worker_logger,storage_tasks_logger

[handlers]
keys=consoleHandler

[formatters]
keys=standardFormatter

[logger_root]
level=INFO
handlers=consoleHandler

[logger_httpx]
level=WARNING
handlers=consoleHandler
qualname=httpx
propagate=0

[logger_telegram]
level=INFO
handlers=consoleHandler
qualname=telegram
propagate=0

[handler_consoleHandler]
class=StreamHandler
level=DEBUG
formatter=standardFormatter
args=(sys.stdout,)

[formatter_standardFormatter]
format=%(asctime)s - %(name)s - %(levelname)s - %(message)s
```

#### Adjusting Log Levels

To increase verbosity for specific components, modify or create a custom `logging.conf`:

```ini
[logger_family_assistant_llm]
level=DEBUG
handlers=consoleHandler
qualname=family_assistant.llm
propagate=0
```

### LLM Message Debugging

Set `DEBUG_LLM_MESSAGES=true` to log detailed LLM request/response payloads:

```bash
DEBUG_LLM_MESSAGES=true
```

This enables logging of:

- Full message history sent to LLM
- Tool definitions and tool choice
- Complete LLM responses

**Warning**: This produces verbose output and may log sensitive user data. Use only for debugging in
development or controlled environments.

Example output:

```
2025-01-10 14:30:45,123 - family_assistant.llm - INFO - LLM Request to gemini/gemini-2.5-pro:
[{"role": "system", "content": "..."}, {"role": "user", "content": "What's the weather?"}]
```

### LLM Debug Mode

For debugging LLM provider issues:

```bash
DEBUG_LLM_MESSAGES=true
```

This enables debug logging for LLM API calls to OpenAI, Anthropic, Google, and other providers.

______________________________________________________________________

## Metrics

Family Assistant exports Prometheus metrics on a port of its own — **9090** by default, not the
application port. The application port is typically published by an Ingress in its entirety, and
token spend, model line-up and error rates are not public information; a separate port keeps the
exporter reachable from inside the cluster and nowhere else.

```
curl http://localhost:9090/metrics    # from inside the container or pod
```

The exporter is **off by default and binds loopback when enabled**, because the endpoint has no
authentication of its own and carries data that is not public. Turn it on with
`METRICS_ENABLED=true`, and set `METRICS_BIND_HOST=0.0.0.0` when the scraper is not on the same host
— a Kubernetes pod scrape reaching the pod IP, for instance. Getting that wrong breaks scraping,
which is visible; the opposite default would publish the data, which is not. `METRICS_PORT` moves
the port. The rationale and the chokepoints the numbers come from are in
[docs/design/prometheus-metrics.md](../design/prometheus-metrics.md).

Standard process and Python runtime metrics (`process_resident_memory_bytes`, `python_gc_*`, …) are
exported alongside the application ones.

**What is counted.** Chat (streamed or not), structured output (tool-call review), embeddings, image
generation, video generation, and managed-agent runs — plus every tool execution, including one run
later from an approved durable confirmation. Successful, failed, cancelled and abandoned calls each
record exactly one outcome.

**What is not.** The Gemini Live audio session behind the Asterisk phone integration is billable and
is not counted here. It is a bidirectional session rather than a request, so it does not fit the
call-and-usage shape the rest of these metrics share, and its `usage_metadata` arrives per server
message with semantics this deployment has not confirmed — a wrong token total would be worse than a
missing one. Phone-call spend has to be read from the provider's own billing until that is settled.

Not every provider reports tokens. Google's embedding API reports only billable characters, and the
image models that bill per image report no usage block. Those emit no token buckets, and
`family_assistant_llm_calls_total` is the meter for them.

### LLM

Every LLM metric carries the same five labels:

| Label            | Meaning                                                                  |
| ---------------- | ------------------------------------------------------------------------ |
| `profile`        | The processing profile whose turn made the call; `none` outside a turn   |
| `provider`       | `anthropic`, `openai`, `google`, …                                       |
| `model`          | The model as configured                                                  |
| `resolved_model` | The model the provider reports serving (an alias resolves to a snapshot) |
| `operation`      | `chat`, `structured`, `embedding`, `image`, or the managed agent's name  |

| Metric                                              | Type      | Extra labels            |
| --------------------------------------------------- | --------- | ----------------------- |
| `family_assistant_llm_tokens_total`                 | Counter   | `kind`                  |
| `family_assistant_llm_calls_total`                  | Counter   | `outcome`, `error_type` |
| `family_assistant_llm_cache_misses_total`           | Counter   | `reason`                |
| `family_assistant_llm_call_duration_seconds`        | Histogram | `outcome`               |
| `family_assistant_llm_time_to_first_output_seconds` | Histogram | —                       |

`kind` splits tokens into **disjoint** buckets, normalised so that they mean the same thing on every
provider — providers disagree about whether their own cache and reasoning counts are separate
buckets or subsets, and that correction is applied before export rather than in every query:

| `kind`           | Meaning                                                                 |
| ---------------- | ----------------------------------------------------------------------- |
| `input_uncached` | Prompt tokens neither read from nor written to the prompt cache         |
| `input_image`    | Uncached prompt tokens that were image rather than text, where reported |
| `cache_read`     | Prompt tokens served from the prompt cache                              |
| `cache_write`    | Prompt tokens written into the prompt cache at its default lifetime     |
| `cache_write_1h` | Prompt tokens written into the prompt cache with a one-hour lifetime    |
| `output`         | Generated tokens, excluding reasoning                                   |
| `output_image`   | Generated tokens that were image rather than text, where reported       |
| `reasoning`      | Reasoning / thinking tokens                                             |
| `tool_use`       | Tokens the provider spent running its own server-side tools             |

A bucket a provider does not report is absent rather than zero, so no `cache_read` series means
"this provider or model does not report caching", not "nothing was cached".

Where a provider reports both caching and a modality split, cached image tokens belong to
`cache_read` alone — `input_image` carries only the uncached remainder, so the prompt tiers still
sum to the prompt. Those tokens are therefore priced as cached rather than as cached *image* tokens;
no provider here prices the two apart today.

The buckets are **billing tiers**, which is what makes cost a single join against a price table on
`(model, kind)`. A price table that omits `tool_use`, `input_image`, `output_image` or
`cache_write_1h` will silently drop that spend from the join, so give every bucket a price —
including the ones a given model never emits.

Anthropic's `cache_write_1h` is billed at 2× the input price and `cache_write` at 1.25×.

`family_assistant_llm_cache_misses_total` counts calls whose prompt diverged from the previous call
in the same conversation, labelled with where the provider says it diverged — `system_changed`,
`tools_changed`, `messages_changed`, `model_changed` — or why no comparison was made
(`previous_message_not_found`, `unavailable`, `pending`). Only Anthropic's streamed calls report it
today. A call with no divergence is not counted, so compare against
`family_assistant_llm_calls_total` for a rate. Some divergences are expected — the final iteration
of a turn drops the tool list — so watch for a new reason appearing or a familiar one becoming
common; each divergence is also logged as a warning naming the reason.

`family_assistant_llm_time_to_first_output_seconds` is only observed for streamed calls, where it is
the latency the user actually feels.

### Tools and turns

| Metric                                   | Type      | Labels                       |
| ---------------------------------------- | --------- | ---------------------------- |
| `family_assistant_tool_calls_total`      | Counter   | `profile`, `tool`, `outcome` |
| `family_assistant_tool_duration_seconds` | Histogram | `profile`, `tool`            |
| `family_assistant_turns_total`           | Counter   | `profile`, `outcome`         |
| `family_assistant_turn_duration_seconds` | Histogram | `profile`, `outcome`         |
| `family_assistant_turns_in_progress`     | Gauge     | `profile`                    |

Tool `outcome` is how the *execution* ended: `returned`, `denied` (refused by tool policy),
`not_found`, `cancelled`, or `error`. `returned` is deliberately not called "success" — a tool
reports an expected failure by returning a result, and that result carries no status field, so
nothing can tell the two apart. Treat a tool error rate as counting executions that never completed,
not tasks that went wrong. Turn `outcome` is `success`, `error`, or `cancelled` — a browser that
navigated away mid-turn is not a failure.

### Decision-model filtering

| Metric                                             | Type      | Labels                                 |
| -------------------------------------------------- | --------- | -------------------------------------- |
| `family_assistant_decision_filter_decisions_total` | Counter   | `surface`, `mode`, `outcome`, `change` |
| `family_assistant_decision_filter_latency_seconds` | Histogram | `surface`, `outcome`                   |

One run of a [decision model as a search filter](CONFIGURATION_REFERENCE.md#decision-models).
`outcome` is `decided`, `timeout` or `error`. `change` compares the set the decision model keeps
with what the surface's own scoring keeps: `same`, `narrowed`, `widened`, `different`, or `none`
without an answer. In shadow mode it is the evaluation signal; each run also logs one
`Decision <surface> filter` line with the probabilities and both sets.

### Task queue

The background task queue's health, from the two chokepoints every task passes through: the
repository's `enqueue` and the worker's processing path.

| Metric                                      | Type      | Labels                             |
| ------------------------------------------- | --------- | ---------------------------------- |
| `family_assistant_tasks_enqueued_total`     | Counter   | `task_type`, `priority`            |
| `family_assistant_tasks_processed_total`    | Counter   | `task_type`, `priority`, `outcome` |
| `family_assistant_task_duration_seconds`    | Histogram | `task_type`, `priority`            |
| `family_assistant_tasks_queued`             | Gauge     | `priority`, `state`                |
| `family_assistant_task_due_latency_seconds` | Gauge     | `priority`                         |

`priority` is the queue lane the task runs in: `interactive` for work somebody is waiting on or
expects at a particular time, `background` for work that catches up when nothing interactive is due.
The queue always takes a due interactive task before any background one, so the two lanes have
different expectations and are worth reading apart.

Task `outcome` is how the *execution* ended: `completed`, `retried` (it failed and the queue will
try again) or `failed` (it failed and the queue has given up). A task that succeeds on its third
attempt therefore records two `retried` and one `completed`. The duration histogram times the
handler alone, not the bookkeeping around it, so it answers which task types hold a worker long
enough to delay everything behind them.

`family_assistant_tasks_queued` counts what the queue still owns; `done` and `failed` rows are
history, and the processed counter has them:

| `state`      | Meaning                                                         |
| ------------ | --------------------------------------------------------------- |
| `scheduled`  | Pending, with a scheduled time still in the future              |
| `due`        | Eligible to run and not yet claimed by a worker                 |
| `processing` | Claimed by a worker that is still within the reclaim window     |
| `stalled`    | Claimed more than 15 minutes ago — the worker probably died     |
| `exhausted`  | Pending with its retries spent, so nothing will ever dequeue it |

**`family_assistant_task_due_latency_seconds{priority="interactive"}` is the metric to alert on.**
It is the age of the oldest task in the lane that is eligible to run and has not been claimed, and
it is near zero on a healthy queue. Background latency is expected to rise while interactive work is
being served, which is the design working, not a fault. Depth cannot replace it: a task type that
enqueues its own continuation holds exactly one row at a time, so a chain that starves everything
else for an hour still reads as a depth of zero. Both gauges are sampled once per health-check
period by the worker pool's health monitor, not by each worker. See
[docs/design/task-queue-priority-lanes.md](../design/task-queue-priority-lanes.md) for the ordering
rules these numbers describe.

### Indexing

| Metric                                      | Type    | Labels                   |
| ------------------------------------------- | ------- | ------------------------ |
| `family_assistant_indexing_documents_total` | Counter | `source_type`, `outcome` |

`outcome` is `embedded` (an embedding provider call was made and billed) or `skipped_unchanged` (the
stored embedding already covered that text under that model, so no call was made). The ratio is the
health signal, not either count on its own: indexing is enqueued redundantly by design — a backfill
walk, one task per row of a turn, task retries — and the skip is what keeps that from costing money.

### Useful queries

Token spend per profile, in tokens per second:

```promql
sum by (profile) (rate(family_assistant_llm_tokens_total[1h]))
```

What is driving the spend — chat, tool-call review, agent runs, embeddings:

```promql
sum by (operation) (rate(family_assistant_llm_tokens_total[1h]))
```

Which profile is spending on reasoning rather than answers:

```promql
sum by (profile) (rate(family_assistant_llm_tokens_total{kind="reasoning"}[1h]))
  / sum by (profile) (rate(family_assistant_llm_tokens_total{kind=~"output|reasoning"}[1h]))
```

Prompt-cache hit rate — the denominator is the reconstructed full prompt, which is what makes this
comparable across providers:

```promql
sum by (model) (rate(family_assistant_llm_tokens_total{kind="cache_read"}[1h]))
  / sum by (model) (
      rate(family_assistant_llm_tokens_total{kind=~"input_uncached|input_image|cache_read|cache_write|cache_write_1h"}[1h])
    )
```

Which part of the prompt is breaking the cache, per profile:

```promql
sum by (profile, reason) (rate(family_assistant_llm_cache_misses_total[1h]))
```

Whether a profile is being served by its configured model or by a fallback:

```promql
sum by (profile, model, resolved_model) (rate(family_assistant_llm_calls_total[1h]))
```

What fraction of indexing passes are paying for an embedding. On a corpus that is not growing this
should sit near zero; a sustained rise means indexing has come loose from what is already stored,
and the embedding bill will follow:

```promql
sum by (source_type) (rate(family_assistant_indexing_documents_total{outcome="embedded"}[1h]))
  / sum by (source_type) (rate(family_assistant_indexing_documents_total[1h]))
```

LLM calls per turn, which is where a runaway tool loop shows up. Scoped to `operation="chat"`,
because the iteration cap counts model turns: structured output adds a call per reviewed tool call,
and a delegated `coder` or Deep Research run increments the numerator without ever entering the
streaming loop that produces a turn, so an unscoped ratio is inflated for profiles that delegate and
undefined for those that only delegate.

```promql
sum by (profile) (rate(family_assistant_llm_calls_total{operation="chat"}[1h]))
  / sum by (profile) (rate(family_assistant_turns_total[1h]))
```

Error rate by provider:

```promql
sum by (provider) (rate(family_assistant_llm_calls_total{outcome="error"}[15m]))
  / sum by (provider) (rate(family_assistant_llm_calls_total[15m]))
```

Estimated cost, if you keep a price table in a recording rule — prices are deliberately not compiled
into the binary, where they would go stale silently:

```promql
sum by (profile) (
  rate(family_assistant_llm_tokens_total[1h]) * on (model, kind) group_left
    llm_price_per_token
)
```

How long the oldest due task has been waiting, straight from the database when the exporter is not
available. On PostgreSQL:

```sql
SELECT priority, max(now() - COALESCE(scheduled_at, created_at))
  FROM tasks
 WHERE status = 'pending'
   AND retry_count <= max_retries
   AND (scheduled_at IS NULL OR scheduled_at <= now())
 GROUP BY priority;
```

On SQLite, which has no `now()` and no interval arithmetic, the same reading in seconds:

```sql
SELECT priority,
       max((julianday('now') - julianday(COALESCE(scheduled_at, created_at))) * 86400)
  FROM tasks
 WHERE status = 'pending'
   AND retry_count <= max_retries
   AND (scheduled_at IS NULL OR scheduled_at <= strftime('%Y-%m-%d %H:%M:%f', 'now'))
 GROUP BY priority;
```

The retry predicate matters: a pending row whose retries are spent is `exhausted`, not `due`, and
without it an old exhausted row reports an arbitrarily high latency while the exported gauge reads
zero.

A task type that regenerates itself — its enqueue rate tracks its completion rate one for one while
the queue never grows:

```promql
sum by (task_type) (rate(family_assistant_tasks_enqueued_total[15m]))
```

Which task types are holding workers:

```promql
histogram_quantile(
  0.95,
  sum by (le, task_type) (rate(family_assistant_task_duration_seconds_bucket[1h]))
)
```

______________________________________________________________________

## Alerting Recommendations

### Critical Alerts

These require immediate attention:

| Condition                    | Threshold    | Suggested Action              |
| ---------------------------- | ------------ | ----------------------------- |
| Health check failing         | 3+ failures  | Investigate and restart       |
| Telegram Conflict error      | Any          | Check for duplicate instances |
| Database connection failures | 5+ in 5 min  | Check database availability   |
| LLM API errors (5xx)         | 10+ in 5 min | Check provider status         |
| Memory usage                 | > 90%        | Scale up or investigate leaks |

### Warning Alerts

These indicate potential issues:

| Condition                  | Threshold | Suggested Action           |
| -------------------------- | --------- | -------------------------- |
| LLM request latency        | p95 > 30s | Review model selection     |
| HTTP request latency       | p95 > 5s  | Investigate slow endpoints |
| Error rate                 | > 5%      | Review error logs          |
| Task due latency           | > 5 min   | Check worker capacity      |
| Stalled or exhausted tasks | Any       | Investigate the task type  |
| Disk usage                 | > 80%     | Clean up or expand storage |

### Example Prometheus Alert Rules

```yaml
groups:
  - name: family-assistant
    rules:
      - alert: HealthCheckFailing
        expr: probe_success{job="family-assistant-health"} == 0
        for: 1m
        labels:
          severity: critical
        annotations:
          summary: "Family Assistant health check failing"

      - alert: HighLLMLatency
        expr: >-
          histogram_quantile(
            0.95,
            sum by (le, profile) (
              rate(family_assistant_llm_call_duration_seconds_bucket[15m])
            )
          ) > 30
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "High LLM response latency (p95 > 30s) on {{ $labels.profile }}"

      - alert: LLMCallsFailing
        expr: >-
          sum by (provider) (rate(family_assistant_llm_calls_total{outcome="error"}[15m]))
            / sum by (provider) (rate(family_assistant_llm_calls_total[15m])) > 0.1
        for: 15m
        labels:
          severity: warning
        annotations:
          summary: "Over 10% of {{ $labels.provider }} LLM calls are failing"

      - alert: TaskQueueDueLatency
        expr: family_assistant_task_due_latency_seconds{priority="interactive"} > 300
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "Oldest due interactive task has been waiting over 5 minutes"

      - alert: StalledTasks
        expr: family_assistant_tasks_queued{state="stalled"} > 0
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "Tasks are stuck in processing past the reclaim cutoff"

      - alert: ExhaustedTasks
        expr: family_assistant_tasks_queued{state="exhausted"} > 0
        for: 15m
        labels:
          severity: warning
        annotations:
          summary: "Tasks are pending with their retries spent and will never run"

      - alert: HighErrorRate
        expr: rate(http_requests_total{status=~"5.."}[5m]) / rate(http_requests_total[5m]) > 0.05
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "HTTP error rate above 5%"
```

______________________________________________________________________

## Troubleshooting with Logs

### Common Log Patterns

#### Startup Sequence

Normal startup logs:

```
INFO - Initialized config with code defaults.
INFO - Loaded and merged configuration from config.yaml
INFO - Resolved 3 service profiles. Default ID: default_assistant
INFO - Starting application via Assistant class...
INFO - Stored final AppConfig in FastAPI app state.
```

#### Telegram Polling Issues

```
WARNING - Health check failing due to Telegram Conflict: ...
```

**Cause**: Another instance is using the same bot token. **Solution**: Ensure only one instance is
running, or use webhooks for multiple replicas.

#### LLM API Errors

```
ERROR - LLM response structure unexpected or empty for model gemini/gemini-2.5-pro
WARNING - LLM Request failed: API rate limit exceeded
```

**Cause**: Provider issues or quota exhaustion. **Solution**: Check provider dashboard, implement
retry logic, or switch models.

#### Database Connection Issues

```
ERROR - Database connection failed: connection refused
```

**Cause**: Database unreachable. **Solution**: Verify `DATABASE_URL`, check database
container/service status.

#### MCP Server Failures

```
ERROR - MCP server 'brave' failed to initialize within 60 seconds
WARNING - Environment variable expansion failed in MCP config: ...
```

**Cause**: MCP server process failed to start or missing environment variables. **Solution**: Check
MCP configuration, verify required environment variables.

#### MCP Tool List Changes

```
INFO - MCP server 'brave' reported a changed tool list on health check: now 3 tool(s) (added: brave_search; removed: none)
```

**Cause**: Periodic connection health checks (`mcp_health_check_interval_seconds`, default 30s) use
lightweight pings to verify transport liveness without polling full schemas. Tool discovery is
decoupled from health checking: tool lists are retrieved on initial startup, upon server
reconnection, on demand via `refresh_server_tools`, or periodically when
`mcp_tool_refresh_interval_seconds` (default: 1800s / 30m; `null` to disable) has elapsed. When a
refresh detects changes to available tools, this log line is emitted. A server that initially
reported an incomplete or empty tool set recovers when tool refresh runs, upon reconnection, or via
on-demand refresh. **Solution**: none needed for routine updates. If updated tool definitions are
needed immediately without waiting for the refresh interval, reconnect the server or trigger
on-demand refresh. A server that flips its list back and forth every cycle is misbehaving; check
that server's own logs.

### Debugging Tips

1. **Enable DEBUG_LLM_MESSAGES** to see full LLM request/response cycles
2. **Check health endpoint** first for quick status assessment
3. **Filter by logger name** to focus on specific components:
   ```bash
   grep "family_assistant.llm" logs.txt
   ```
4. **Look for ERROR and WARNING** patterns:
   ```bash
   grep -E "(ERROR|WARNING)" logs.txt | tail -50
   ```
5. **Correlate by timestamp** when investigating specific incidents

### Where to Look for Issues

| Issue Type              | Logger/Component                   |
| ----------------------- | ---------------------------------- |
| LLM request failures    | `family_assistant.llm`             |
| Telegram bot issues     | `telegram`, health endpoint logs   |
| Database errors         | `family_assistant.storage`         |
| Tool execution problems | `family_assistant.tools`           |
| Calendar integration    | `caldav`, `family_assistant.tools` |
| Background tasks        | `family_assistant.task_worker`     |
| Web API issues          | `family_assistant.web`             |
| MCP server problems     | `family_assistant.tools.mcp`       |

______________________________________________________________________

## Example Setups

### Basic Logging Aggregation

#### Docker Compose with Loki

```yaml
version: "3.8"
services:
  family-assistant:
    image: family-assistant:latest
    logging:
      driver: loki
      options:
        loki-url: "http://loki:3100/loki/api/v1/push"
        loki-batch-size: "400"

  loki:
    image: grafana/loki:latest
    ports:
      - "3100:3100"
    volumes:
      - loki-data:/loki

  grafana:
    image: grafana/grafana:latest
    ports:
      - "3000:3000"
    environment:
      - GF_AUTH_ANONYMOUS_ENABLED=true
```

#### Kubernetes with Fluent Bit

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: fluent-bit-config
data:
  fluent-bit.conf: |
    [INPUT]
        Name              tail
        Path              /var/log/containers/family-assistant*.log
        Parser            docker
        Refresh_Interval  10

    [OUTPUT]
        Name          forward
        Match         *
        Host          fluentd
        Port          24224
```

### Prometheus/Grafana Stack

Scrape the metrics port (9090 by default), not the application port — and note that the metrics port
is deliberately **not** on the Kubernetes Service. `deploy/service.yaml` publishes only port 80 to
the application's 8000, because the Service backs a public Ingress; a static target of
`family-assistant:9090` would never resolve.

**Kubernetes** — discover pods rather than the Service. With the Prometheus Operator or
VictoriaMetrics Operator, a pod scrape selecting the workload's labels:

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMPodScrape
metadata:
  name: family-assistant
spec:
  selector:
    matchLabels:
      app: family-assistant
  podMetricsEndpoints:
    - port: metrics
      interval: 30s
```

The container must declare the port for `port: metrics` to match:

```yaml
ports:
  - name: metrics
    containerPort: 9090
```

Plain Prometheus without an operator wants `kubernetes_sd_configs` with a `role: pod` job and the
same label filter — again, not a static target.

**Docker Compose** — use the compose service name, which is the DNS name on the shared network. In
the devcontainer stack that service is `backend`, so:

```yaml
scrape_configs:
  - job_name: "family-assistant"
    static_configs:
      - targets: ["backend:9090"]
    scrape_interval: 30s
```

```yaml
version: "3.8"
services:
  prometheus:
    image: prom/prometheus:latest
    volumes:
      - ./prometheus.yml:/etc/prometheus/prometheus.yml
    ports:
      - "9091:9090"

  grafana:
    image: grafana/grafana:latest
    ports:
      - "3000:3000"
    environment:
      - GF_SECURITY_ADMIN_PASSWORD=admin
    volumes:
      - grafana-data:/var/lib/grafana
```

### Uptime Monitoring

Use external monitoring services to check the `/health` endpoint:

- **UptimeRobot**: Free tier supports 50 monitors
- **Pingdom**: Enterprise-grade monitoring
- **Better Stack (formerly Better Uptime)**: Incident management included

Example check configuration:

- URL: `https://your-domain.com/health`
- Method: GET
- Expected status: 200
- Interval: 1 minute
- Alert after: 2 failures

______________________________________________________________________

## Related Documentation

- [CONFIGURATION_REFERENCE.md](CONFIGURATION_REFERENCE.md) - Complete environment variable reference
- [../deployment/DEPLOYMENT.md](../deployment/DEPLOYMENT.md) - Deployment guide (if available)
