# Observability

Telemetry package for the NOUS backend. Three pillars — metrics, tracing, structured logging. At startup `backend/src/main.py` calls `configure_logging()`, `configure_tracing()` and `configure_metrics()` from this package, then `instrument_app(app)`, which adds `ObservabilityMiddleware` to the FastAPI app.

## What is instrumented

- Every HTTP request (latency, status, user role) via `ObservabilityMiddleware`
- SQLAlchemy query execution via SQLAlchemy engine events
- Redis commands via client-method wrapping
- Outbound `httpx` calls via client-method wrapping
- Document processing pipeline (queue depth, per-file duration, entity/embedding counts)
- RAG quality scores (relevancy, faithfulness, contextual relevancy) against SLO thresholds
- Search queries (duration, result count, precision/recall)
- ML inference (model name, duration, confidence)
- System resources (CPU, memory, disk, network) collected every 30 s
- SLO compliance evaluated continuously; alert callbacks fire on status transitions

## Key files

| File                                   | Purpose                                                                                                                                                                                                                                                                  |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `config.py`                            | `ObservabilityConfig` (Pydantic settings) — OTEL endpoint, log level, Prometheus port, SLO targets                                                                                                                                                                       |
| `instrumentation.py`                   | `ObservabilityMiddleware`, `DatabaseInstrumentation`, `RedisInstrumentation`, `HTTPClientInstrumentation`; `instrument_app()` / `instrument_services()` helpers                                                                                                          |
| `metrics.py`                           | OpenTelemetry `MeterProvider` with a Prometheus reader, plus OTLP push (15 s) only when `OTEL_EXPORTER_OTLP_ENABLED=true`; `MetricsRegistry`, `PerformanceTracker`, `record_rag_metrics()`, `record_search_metrics()`                                                  |
| `metrics_endpoint.py`                  | `GET /metrics`: Prometheus text exposition of the default `REGISTRY`, gated by `METRICS_BEARER_TOKEN` (404 when unset)                                                                                                                                                   |
| `tracer.py`                            | OpenTelemetry `TracerProvider` → OTLP gRPC exporter (Jaeger port 4317); B3 propagation; `trace_span`, `async_trace_span`, `@trace_function`, `@trace_async_function` decorators; correlation-ID helpers                                                                  |
| `logging.py`                           | structlog pipeline with JSON output; `StructuredFormatter` injects `trace_id`, `span_id`, `correlation_id`, `user_id`, `tenant_id` into every record; `correlation_context()` context manager; `log_security_event()`, `log_performance_event()`, `log_business_event()` |
| `sentry.py`                            | `init_sentry()` — gated on `SENTRY_DSN`; integrates FastAPI, SQLAlchemy, Redis, httpx, asyncio, stdlib logging; scrubs `Authorization`/`Cookie`/`x-api-key` before send                                                                                                  |
| `slo_monitoring.py`                    | `SLOMonitor` with `SLOStatus` state machine (compliant → warning → violation → critical); feeds `record_slo_metrics()` called per request in middleware                                                                                                                  |
| `performance_optimization.py`          | Connection pool manager, cache manager                                                                                                                                                                                                                                   |
| `celery_queue_metrics.py`              | Prometheus collector exporting Celery broker (Redis) queue depths, the backlog signal for autoscaling                                                                                                                                                                    |
| `performance_testing.py`               | In-process load-test runner; `RAGPerformanceTestSuite`                                                                                                                                                                                                                   |

## Prometheus metrics

`configure_metrics()` in `metrics.py` attaches an OpenTelemetry `PrometheusMetricReader`, which exposes the OTel instruments through the `prometheus_client` default `REGISTRY`. The agent metrics in `src/services/agent/observability.py` and the `celery_queue_depth` collector from `celery_queue_metrics.py` (registered by `main.py`) live on the same registry. `instrument_app()` reuses the meter `main.py` configured (`get_meter()`), because OpenTelemetry keeps the first global `MeterProvider` it is given. An explicit second `configure_metrics()` call (tests) shuts the previous provider down, so only one reader is registered.

`metrics_endpoint.py` serves that registry at `GET /metrics` (GOO-451), outside the OpenAPI schema:

- `METRICS_BEARER_TOKEN` unset or shorter than 32 characters, or `ENABLE_METRICS=false`: 404.
- Otherwise the caller must send `Authorization: Bearer <METRICS_BEARER_TOKEN>`, compared in constant time; anything else, including a user JWT, gets 401.
- `MultiTenancyMiddleware` exempts exactly `/metrics`, since the scrape token is not a user JWT. `TrustedHostMiddleware` still applies, so the scraper's host must be in `TRUSTED_HOSTS`.
- Each process has its own registry and multiprocess mode is not used, so a scrape shows one API worker (the deployed config runs one) and no Celery process.

The OTel exporter adds the instrument's unit to the exported name when the name does not already end with it, and adds `_total` to counters: `do_kb_ingest_total` (unit `documents`) is exported as `do_kb_ingest_documents_total`, `file_processing_total` as `file_processing_files_total`, `search_results_count` as `search_results_count_results_*`. Query the exported names. To set up a scraper, see `monitoring/README.md`.

Instruments created by `initialize_default_metrics()` in `metrics.py`:

**HTTP**

- `http_requests_total` / `http_request_duration_seconds` — recorded per request by `ObservabilityMiddleware`
- `http_requests_active`

**Database**

- `database_connections_active` / `database_query_duration_seconds` / `database_queries_total`

**Search and RAG**

- `search_requests_total` / `search_duration_seconds` / `search_results_count` — via `record_search_metrics()`
- `rag_answer_relevancy_score` / `rag_faithfulness_score` / `rag_contextual_relevancy_score` — histograms via `record_rag_metrics()`, SLO thresholds 0.7 / 0.9 / 0.7
- `rag_do_kb_read_total` / `rag_do_kb_cohere_rerank_total` / `do_kb_ingest_total`

**File processing**

- `file_processing_duration_seconds` / `file_processing_total` / `file_processing_errors_total`

**System**

- `system_cpu_usage_percent` / `system_memory_usage_bytes` / `system_disk_usage_bytes`

The agent registry metrics include `agent_execution_duration_seconds` and `agent_tool_calls_total`. When `OTEL_EXPORTER_OTLP_ENABLED=true`, `configure_metrics()` also pushes to `OTEL_EXPORTER_OTLP_ENDPOINT` (default `http://jaeger:4317`) every 15 s; it is off by default.

## Distributed tracing

Spans are exported via OTLP gRPC to Jaeger. B3 multi-format propagation is used for cross-service headers. Every span carries `service.name`, `service.version`, `deployment.environment`, and `service.instance.id` from the OTel resource.

Use `trace_span` / `async_trace_span` for ad-hoc spans, or decorate functions with `@trace_function` / `@trace_async_function`. Correlation IDs are injected into OTel baggage and propagated outbound via `get_trace_headers()`.

## Structured logging conventions

All application code should call `get_logger(__name__)` from this package (returns a `structlog.BoundLogger`). The pipeline outputs JSON with these standard fields on every record:

```
timestamp  level  logger  message  service  environment  version
correlation_id  request_id  user_id  tenant_id  trace_id  span_id
```

Wrap request-scoped context in `correlation_context(correlation_id, user_id, ...)` — it sets `contextvars` and OTel baggage for the duration. Third-party loggers (`uvicorn.access`, `sqlalchemy.engine`, `httpx`, `opentelemetry`) are suppressed to WARNING or higher.

## Sentry

Call `init_sentry()` before constructing the FastAPI app. It is a no-op when `SENTRY_DSN` is absent. Traces sample rate defaults to 0.1 in production, 1.0 elsewhere. The send hooks strip request bodies, filename and credential headers, cookies, and stack-frame local variables from error and transaction events.

## SLO targets (defaults)

| SLO               | Target   |
| ----------------- | -------- |
| p95 response time | 3 000 ms |
| p99 response time | 5 000 ms |
| Error rate        | ≤ 0.5 %  |
| Availability      | ≥ 99.5 % |

Override via environment variables (`SLO_RESPONSE_TIME_P95_TARGET`, etc.).
