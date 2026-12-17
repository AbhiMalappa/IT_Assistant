# IT_Assistant: AI Observability Plan

**Goal:** make IT_Assistant fully observable (metrics, events, logs, traces) using OpenTelemetry, view it locally while learning, and send it to **Splunk Observability Cloud (Agent Observability, powered by Galileo)** for evaluation, guardrails and enterprise-style monitoring.

**How to use this file:** put it in the repo (for example `docs/OBSERVABILITY_PLAN.md`) and work through it with Claude Code one phase at a time. Each phase ends with acceptance criteria. Don't start a phase until the previous one passes.

**Principles**
- Instrument once with **OpenTelemetry**; change destinations through configuration, never app code.
- Follow **OTel GenAI semantic conventions** (`gen_ai.*`) where they exist; use the `it_assistant.*` prefix for app-specific names.
- **Privacy first:** incident data contains names (caller, opened_by, assigned_to). Redact before anything leaves the machine.
- Observability must never break the bot: telemetry failures are caught and logged, never raised to the user.

---

## 0. Current state (from repo review)

- Agent loop in `bot/agent.py` (`run()`): Haiku by default, upgrades to Sonnet after `forecast_incidents` / `run_anomaly_detection`.
- 7 tools in `bot/tools.py`: `search_incidents` (OpenAI embeddings → Pinecone), `get_incident_by_number`, `get_all_by_system` (Supabase), `sql_query` (psycopg2 → Postgres), `forecast_incidents`, `run_anomaly_detection`, `plot_chart`.
- Slack entry in `bot/slack_handler.py` (Bolt, socket mode, started in a background thread from `main.py`).
- Conversation memory in Supabase (`conversation_messages`, already stores `tool_used`, `sql_query`).
- **Observability today:** none. Two `print()` calls in `slack_handler.py`. No tests, no evals.

---

## Phase 0: Prerequisites and safety fixes

Do these first. Security fixes ship before new features.

1. **SQL guard hardening** (`bot/tools.py`, `sql_query`):
   - Create a **read-only Postgres role** (SELECT only on `incidents` and `time_series_metrics`) and use it only for `sql_query` (new env var, e.g. `DATABASE_URL_READONLY`).
   - Reject any query containing `;` (multi-statement).
   - Add unit tests for the guard: multi-statement, non-SELECT, disallowed table, CTE, missing LIMIT.
2. **Cleanup:** remove or archive `bot/rag_pipeline.py` (dead code); fix README (it lists a `forecasting/tool.py` that doesn't exist).
3. **Dependencies:** upgrade the `anthropic` SDK and update model IDs to current ones. Pin versions.
4. **Version info:** expose `APP_VERSION` and git commit (Railway provides commit SHA as an env var; verify the name) for use as resource attributes.

**Acceptance:** guard tests pass; bot works end to end in Slack; `sql_query` connects with the read-only role.

---

## Target architecture

```
IT_Assistant (OTel SDK: traces, metrics, logs/events)
        │ OTLP (gRPC 4317 / HTTP 4318)
        ▼
 OpenTelemetry Collector  ← redaction, batching, resource tags, routing
        │
   ┌────┴─────────────────┬──────────────────────────────┐
   ▼                      ▼                              ▼
 Phoenix (local)       Grafana LGTM (local)          Splunk Observability Cloud
 AI trace viewer,      Prometheus (metrics),         Free Edition
 learning, evals       Loki (logs), Tempo (traces),  ├─ Agent Observability (Galileo):
                       Grafana dashboards/alerts     │   AI traces, evaluators, guardrails
                                                     └─ APM + metrics
```

- **Local (dev):** Docker Compose runs the Collector, Phoenix and `grafana/otel-lgtm`.
- **Cloud:** the Collector also exports to Splunk. On Railway, run the Collector as a second service.
- **Later (out of scope here):** logs to the org's Splunk Platform through HEC; traces to Dynatrace through OTLP. Configuration change only.

---

## Phase 1: Instrumentation foundation (logs + traces)

### 1.1 New module: `observability/`

```
observability/
├── __init__.py
├── setup.py        # init_telemetry(): tracer, meter and logger providers, OTLP exporters, resource
├── logging_setup.py# JSON log formatter that adds trace_id / span_id to every line
├── metrics.py      # all metric instruments defined in one place (Phase 2)
├── events.py       # emit_event(name, **attrs) helper (Phase 2)
├── pricing.py      # model → $/token table, loaded from config (Phase 2)
└── redact.py       # helpers: hash Slack user IDs, truncate large payloads
```

- `init_telemetry()` is called once at the top of `main.py`, before other imports create clients.
- **Resource attributes:** `service.name=it-assistant`, `service.version=<APP_VERSION>`, `deployment.environment=<dev|prod>`, `vcs.commit=<sha>`.
- Exporter endpoint from `OTEL_EXPORTER_OTLP_ENDPOINT` (default: local Collector).
- If the endpoint is unreachable, the app keeps running.

### 1.2 Structured logging

- Replace all `print()` with Python `logging` using the JSON formatter.
- Every line includes: `ts` (UTC ISO 8601), `level`, `logger`, `msg`, `trace_id`, `span_id`, `thread_id` (when known).
- Also export logs through OTel (logs bridge), so they reach Loki and Splunk.

**Log events to write:**

| Event | Level | Fields |
|---|---|---|
| request received | INFO | thread_id, entry_point (mention/dm/slash), message_length |
| llm call finished | INFO | model, input_tokens, output_tokens, stop_reason, duration_ms |
| tool executed | INFO | tool, duration_ms, status |
| tool failed | ERROR | tool, error, stack |
| sql executed | INFO | sql (truncated), rows, duration_ms |
| sql guard rejected | WARN | sql (truncated), reason |
| slack upload failed | ERROR | error |
| response sent | INFO | thread_id, total_duration_ms, iterations, final_model |

Do **not** log full incident records, full prompts, or raw Slack user IDs.

### 1.3 Traces

**Auto-instrumentation** (verify current package names before installing):
- Anthropic SDK: OpenInference Anthropic instrumentor (works with both Phoenix and Splunk Agent Observability), or Splunk's GenAI instrumentation, whichever Splunk's current docs recommend.
- OpenAI SDK (embeddings), psycopg2, httpx/requests (Supabase, Pinecone, Slack API), FastAPI.

**Manual spans** (OTel API, `tracer.start_as_current_span`):

```
slack.handle_event                [SERVER]  thread_id, entry_point, user.hash
└─ agent.run                      [INTERNAL] it_assistant.prompt.hash, final_model, iterations, model_upgraded
   ├─ (auto) LLM call             gen_ai.request.model, gen_ai.usage.input_tokens/output_tokens, stop_reason
   ├─ tool.<name>                 gen_ai.operation.name=execute_tool, gen_ai.tool.name, status, duration
   │   ├─ search_incidents:       query, top_k, filters, result_count, retrieval.top_score
   │   │   ├─ (auto) embedding call
   │   │   └─ vectorstore.query   (manual span around Pinecone if not auto-instrumented)
   │   ├─ sql_query:              db.query.text (truncated), rows, guard.result, guard.reject_reason
   │   │   └─ (auto) postgres query
   │   ├─ forecast_incidents:     periods, group_by, model_selected, mse
   │   ├─ run_anomaly_detection:  method, threshold, anomaly_count
   │   └─ plot_chart:             chart_type, row_count
   ├─ memory.load / memory.save   (conversation_manager, Supabase)
└─ slack.post_reply / slack.upload_file
```

- **Sessions:** set `session.id = thread_id` on the root span, so a whole Slack conversation groups together (Phoenix, Splunk and Langfuse all use this).
- **Context propagation:** Slack handling runs in a background thread. Make sure the root span is created inside the handler so all child spans share one trace.
- **Errors:** set span status to ERROR and call `span.record_exception(e)` in `_execute_tool()`'s except block. Today errors are returned as JSON strings, which would otherwise look like success.
- Store `trace_id` in `conversation_messages` (new column) so feedback and evals can link back to the trace.

**Acceptance (Phase 1):**
- One Slack question produces **one trace** with the full span tree above, visible in Phoenix.
- Every log line for that request has the same `trace_id` as the trace.
- A forced tool error shows as an ERROR span with the exception recorded.
- No `print()` remains in `bot/`.

---

## Phase 2: Metrics and events

### 2.1 Metrics (define all in `observability/metrics.py`)

**Standard GenAI metrics** (OTel semantic conventions; many instrumentors emit these automatically, so check before duplicating):
- `gen_ai.client.token.usage`: histogram, by model and token type (input/output)
- `gen_ai.client.operation.duration`: histogram, by model

**App metrics:**

| Metric | Type | Labels (low cardinality only) | Purpose |
|---|---|---|---|
| `it_assistant.requests` | counter | entry_point, status | usage, error rate |
| `it_assistant.request.duration` | histogram (s) | entry_point | p50/p95/p99 user-facing latency |
| `it_assistant.llm.calls` | counter | model, stop_reason | model mix, `max_tokens` cutoffs |
| `it_assistant.llm.cost_usd` | counter | model | spend |
| `it_assistant.model.upgrades` | counter | trigger_tool | how often Sonnet is used |
| `it_assistant.agent.iterations` | histogram | none | loops / inefficiency |
| `it_assistant.tool.calls` | counter | tool, status | tool mix, failures |
| `it_assistant.tool.duration` | histogram (s) | tool | slow tools |
| `it_assistant.sql.guard_rejections` | counter | reason | bad SQL from the model |
| `it_assistant.sql.rows_returned` | histogram | none | result sizes, capping |
| `it_assistant.retrieval.top_score` | histogram | none | retrieval quality drift |
| `it_assistant.retrieval.empty_results` | counter | none | missed searches |
| `it_assistant.memory.buffer_tokens` | histogram | none | context growth |
| `it_assistant.charts.generated` | counter | chart_type | feature usage |
| `it_assistant.slack.upload_failures` | counter | none | replaces print() |
| `it_assistant.feedback` | counter | rating (up/down) | user satisfaction (Phase 5) |

**Rules:**
- **Never** use thread_id, user, query text or SQL as metric labels (cardinality). Those go on spans and logs.
- **Cost:** compute from token counts using a price table in `observability/pricing.py` loaded from config. Look up current Anthropic and OpenAI prices; don't hardcode guesses.
- Infrastructure metrics (CPU, memory) come from Railway / the host; don't build them.

### 2.2 Events (`observability/events.py`)

Emit as OTel log records with `event.name`, plus a span event where a span is active.

| Event | When | Attributes |
|---|---|---|
| `app.startup` | app starts | version, commit, environment |
| `config.prompt_version` | app starts | SHA-256 of `SYSTEM_PROMPT` (first 12 chars), tool definitions hash |
| `config.models` | app starts | MODEL_DEFAULT, MODEL_COMPLEX |
| `data.sync` | `scripts/sync_incidents.py` finishes | rows_added, rows_updated, rows_deleted, duration |
| `data.reembed` | `scripts/re_embed.py` finishes | vectors_written, embedding_provider, duration |
| `conversation.reset` | `/incident reset` | thread_id |
| `feedback.received` | Phase 5 | rating, trace_id |

Scripts must call `init_telemetry()` too, with `service.name=it-assistant-jobs`.

**Acceptance (Phase 2):** all metrics visible in Grafana (Prometheus) after 10 test questions; startup and prompt-hash events visible; changing `SYSTEM_PROMPT` and restarting produces a new prompt hash.

---

## Phase 3: Collector and local backends

### 3.1 `observability/docker-compose.yml`

- `otel-collector` (`otel/opentelemetry-collector-contrib`), ports 4317/4318
- `phoenix` (`arizephoenix/phoenix`), UI on 6006, accepts OTLP
- `lgtm` (`grafana/otel-lgtm`): Grafana on 3000, with Prometheus, Loki and Tempo inside

### 3.2 `observability/otel-collector-config.yaml`

- **Receivers:** `otlp` (grpc + http)
- **Processors:**
  - `memory_limiter`, `batch`
  - `resource`: ensure `deployment.environment`
  - **Redaction** (`transform` / `attributes` / `redaction` processor): hash or remove attributes containing caller / opened_by / assigned_to / emails; truncate long prompt and output attributes
  - Sampling: keep 100% at this volume (document how tail sampling would work later)
- **Exporters / pipelines:**
  - traces → Phoenix **and** LGTM (Tempo)
  - metrics → LGTM (Prometheus)
  - logs → LGTM (Loki)
  - Splunk exporters added in Phase 4

### 3.3 Grafana starter dashboard (provisioned as JSON in the repo)

- Requests per minute, error rate, p95 request latency
- Tokens and cost per day, by model
- Tool call mix and tool error rate
- Agent iterations distribution, model upgrades
- SQL guard rejections, retrieval top-score trend
- Annotations from `app.startup`, `config.prompt_version` and `data.sync` events

**Acceptance (Phase 3):** `docker compose up` + run bot → same trace appears in Phoenix and Grafana Tempo; dashboard populated; a log line in Loki links to its trace in Tempo through `trace_id`; redaction verified (no caller names in any backend).

---

## Phase 4: Splunk Observability Cloud + Agent Observability (Galileo)

### 4.1 Setup

1. Sign up for **Splunk Observability Cloud Free Edition** (no credit card; Agent Observability included; up to 15 hosts). Use a **personal** account and the repo's sample data, not company incident data.
2. Note your **realm** and create an **ingest access token**.
3. New env vars: `SPLUNK_REALM`, `SPLUNK_ACCESS_TOKEN` (never commit them; add to `.env.example` as placeholders).

### 4.2 Sending data

- **Preferred:** add Splunk exporters to the existing Collector, so the app code doesn't change. Options to verify against current docs: Collector OTLP/HTTP exporter to Splunk's ingest endpoint with the `X-SF-Token` header, or switch to the **Splunk Distribution of the OpenTelemetry Collector**.
- **Agent Observability specifics:** Splunk documents several ways to ingest Python AI telemetry (the OpenTelemetry GenAI utility, the Splunk Agent Observability SDK, and OpenTelemetry/OpenInference integration). Claude Code should read the current docs and choose the one that works with the Phase 1 instrumentation **without re-instrumenting**. Note: Splunk marks its older zero-code AI instrumentation as deprecated.
- Keep Phoenix and Grafana exporters running in parallel for comparison.

### 4.3 What to turn on in Splunk / Galileo

- Confirm AI traces show agent, LLM, tool and retrieval spans (APM → Traces, and the Agent Observability views).
- **Built-in evaluators** on sampled traces: groundedness / context adherence (for `search_incidents` answers), tool selection quality, toxicity, PII. Start with a low sample rate (configurable through environment variables per Splunk docs).
- **Guardrail experiment:** a prompt-injection / unsafe-SQL check on `sql_query` inputs, in flag-only mode first, then blocking.
- **Signals / failure detection:** review what it detects automatically after about 100 traces.
- **Cost and token views:** compare with your own `it_assistant.llm.cost_usd` metric.

**Acceptance (Phase 4):** the same Slack question appears in Phoenix, Grafana and Splunk Agent Observability with matching trace IDs; at least two Galileo evaluators produce scores; one guardrail tested in flag mode; a short write-up of what each tool shows best.

---

## Phase 5: Feedback and evaluation

1. **User feedback:** listen for 👍/👎 reactions on bot replies (Slack `reaction_added` event; add `reactions:read` scope). Map message → `trace_id` through `conversation_messages`. Emit `feedback.received`, increment `it_assistant.feedback`, attach feedback to the trace (Galileo and Phoenix both support annotations/feedback).
2. **Golden dataset** in `evals/golden.jsonl`: 60–100 questions covering all 7 tools, edge cases and out-of-scope questions, each with expected tool and expected answer criteria (and reference SQL for aggregation questions).
3. **Eval runner** `evals/run_evals.py`, which runs the agent on the golden set and records:
   - tool-selection accuracy (expected vs. actual first tool)
   - text-to-SQL execution accuracy (result matches reference SQL result)
   - groundedness of `search_incidents` answers (Galileo evaluator, and your own LLM judge)
   - latency, tokens, cost per question
   - results traced, tagged `run_type=eval` and `eval.run_id`
4. **Judge validation:** hand-label 50 answers; report agreement / Cohen's kappa between your labels, your LLM judge and Galileo's evaluator.
5. **Experiment:** Haiku-only vs. current routing vs. Sonnet-only on the golden set, with bootstrap confidence intervals for accuracy and cost.
6. **CI:** GitHub Action runs the guard unit tests on every PR, and a small eval subset (about 20 questions) on PRs that touch prompts, tools or models. Fail if tool-selection accuracy drops more than an agreed threshold.

**Acceptance (Phase 5):** feedback visible on traces; eval report generated as markdown with numbers and confidence intervals; CI runs.

---

## Phase 6: SLOs and alerts

Define SLOs (starting values; adjust after 2 weeks of data):

| SLI | SLO |
|---|---|
| Successful responses (no error, not `max_tokens`) | ≥ 98% |
| p95 request latency | ≤ 15 s |
| Daily LLM cost | ≤ $X (set your budget) |
| Thumbs-down rate (when ≥ 20 ratings/week) | ≤ 15% |

Alerts (Grafana and/or Splunk detectors):
- error rate above SLO for 10 min
- p95 latency above SLO for 15 min
- daily cost above budget
- SQL guard rejections spike (anomaly)
- groundedness score drops below baseline (Splunk/Galileo)

Each alert links to a short **runbook** in `docs/runbooks/`.

---

## Privacy and data handling (applies to every phase)

- Hash Slack user IDs (`user.hash`); never send raw IDs or names.
- Redact incident person fields (caller, opened_by, assigned_to) and email addresses in the Collector.
- Prompt and completion content: capture in **dev**; in any shared or cloud backend, either redact or disable content capture (instrumentors usually have a setting for this; verify).
- Truncate large attributes (SQL text, tool output) to about 2 KB.
- Secrets only in `.env` / Railway variables; `.env` stays in `.gitignore`.
- Only sample data goes to the personal Splunk account.

---

## Configuration summary (`.env.example` additions)

```
# OpenTelemetry
OTEL_SERVICE_NAME=it-assistant
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
DEPLOYMENT_ENVIRONMENT=dev
APP_VERSION=0.2.0
CAPTURE_LLM_CONTENT=true          # false in shared/cloud environments

# Read-only DB for sql_query
DATABASE_URL_READONLY=

# Splunk Observability Cloud (Phase 4)
SPLUNK_REALM=
SPLUNK_ACCESS_TOKEN=
```

---

## Suggested order of work with Claude Code

1. Phase 0 (one session)
2. Phase 1.1 + 1.2: setup module and logging
3. Phase 1.3: traces → Phoenix only (direct export, no Collector yet)
4. Phase 3: Collector + Docker Compose, then switch the app to export to the Collector
5. Phase 2: metrics and events
6. Phase 4: Splunk / Galileo
7. Phase 5: feedback, golden set, evals, CI
8. Phase 6: SLOs, alerts, runbooks

After each step: run the bot, ask 10 varied questions, check the acceptance criteria, commit.

---

## Reference docs (check current versions; this area changes quickly)

- OpenTelemetry Python: https://opentelemetry.io/docs/languages/python/
- OTel GenAI semantic conventions: https://opentelemetry.io/docs/specs/semconv/gen-ai/
- OTel Collector configuration: https://opentelemetry.io/docs/collector/configuration/
- Arize Phoenix: https://arize.com/docs/phoenix
- Splunk Observability Cloud Free Edition: https://help.splunk.com/en/splunk-observability-cloud/get-started/free-edition
- Splunk AI Agent Monitoring (Python, code-based): https://help.splunk.com/en/splunk-observability-cloud/observability-for-ai/splunk-ai-agent-monitoring/set-up-ai-agent-monitoring/code-based-instrumentation
- Splunk Agent Observability (Galileo) SDK and OpenTelemetry/OpenInference integration: https://agent-observability-docs.splunk.com/sdk-api/third-party-integrations/opentelemetry-and-openinference
