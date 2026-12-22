"""
Automatic instrumentation for the RAG system

Provides comprehensive automatic instrumentation including:
- FastAPI application instrumentation
- Database operation tracing
- HTTP client instrumentation
- Redis operation tracing
- Custom business logic instrumentation
- Service-to-service call tracing
"""

import asyncio
import time
from contextlib import asynccontextmanager
from functools import wraps
from typing import Any, Callable, Dict, Optional

import httpx
import redis
from fastapi import FastAPI, Request, Response
from fastapi.middleware import Middleware
from sqlalchemy import event
from sqlalchemy.engine import Engine
from starlette.middleware.base import BaseHTTPMiddleware

from ..core.config import settings
from .logging import correlation_context, get_logger
from .metrics import (
    increment_counter,
    record_file_processing_metrics,
    record_histogram,
    record_search_metrics,
    track_performance,
)
from .tracer import (
    async_trace_span,
    get_correlation_id,
    get_span_id,
    get_trace_id,
    set_correlation_id,
    set_span_attribute,
    trace_span,
)

logger = get_logger(__name__)


def _route_template(request: Request) -> str:
    """The matched route's path template (``/api/v1/threads/{thread_id}``).

    Metric labels must have bounded cardinality: the raw URL path carries
    ids, so every thread or document would become its own time series.
    Routing records the matched route on the shared ASGI scope, which is
    readable here after ``call_next``. Requests no route matched (404s,
    probes for random paths) collapse into one ``unmatched`` series.
    """
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) and path else "unmatched"


class ObservabilityMiddleware(BaseHTTPMiddleware):
    """Middleware for automatic HTTP request tracing and metrics"""

    async def dispatch(self, request: Request, call_next):
        """Process HTTP request with observability"""
        # Generate correlation ID
        correlation_id = request.headers.get("x-correlation-id") or get_correlation_id()

        # MultiTenancyMiddleware runs before this middleware and places the
        # verified identity on request.state. Public routes have neither field.
        # Caller-supplied x-user-id/x-tenant-id headers are never identity.
        verified_user_id = getattr(request.state, "user_id", None)
        verified_tenant_id = getattr(request.state, "tenant_id", None)
        user_id = str(verified_user_id) if verified_user_id is not None else None
        tenant_id = str(verified_tenant_id) if verified_tenant_id is not None else None
        request_id = request.headers.get("x-request-id")

        # Start correlation context
        with correlation_context(correlation_id, user_id, tenant_id, request_id):
            # Start span for HTTP request
            span_name = f"HTTP {request.method} {request.url.path}"
            async with async_trace_span(
                span_name,
                attributes={
                    "http.method": request.method,
                    # Query strings can contain CLI poll tokens and other
                    # bearer capabilities; never export them in traces.
                    "http.url": str(request.url.replace(query="")),
                    "http.scheme": request.url.scheme,
                    "http.host": request.url.hostname,
                    "http.target": request.url.path,
                    "http.user_agent": request.headers.get("user-agent", ""),
                    "http.client_ip": (
                        request.client.host if request.client else "unknown"
                    ),
                },
            ) as span:
                start_time = time.time()

                # Add correlation ID to response headers
                response = Response()
                response.headers["x-correlation-id"] = correlation_id

                try:
                    # Process request
                    response = await call_next(request)

                    # Record success metrics
                    duration = time.time() - start_time
                    status_code = response.status_code

                    # Update span with response info
                    span.set_attribute("http.status_code", status_code)
                    span.set_status("OK" if 200 <= status_code < 400 else "ERROR")

                    # Record metrics
                    attributes = {
                        "method": request.method,
                        "path": _route_template(request),
                        "status_code": str(status_code),
                        "status_class": f"{status_code // 100}xx",
                    }
                    # User and tenant stay out of metric labels to preserve
                    # bounded cardinality; logs use verified request state.

                    record_histogram(
                        "http_request_duration_seconds", duration, attributes
                    )
                    increment_counter("http_requests_total", attributes=attributes)

                    # Log request completion
                    logger.info(
                        f"HTTP Request: {request.method} {request.url.path} -> {status_code}",
                        duration=duration,
                        method=request.method,
                        path=request.url.path,
                        status_code=status_code,
                        user_id=user_id,
                        tenant_id=tenant_id,
                    )

                    # Add timing header
                    response.headers["x-process-time"] = str(duration)
                    response.headers["x-correlation-id"] = correlation_id

                    return response

                except Exception as e:
                    # Record error metrics
                    duration = time.time() - start_time
                    error_attrs = {
                        "method": request.method,
                        "path": _route_template(request),
                        "error_type": type(e).__name__,
                    }

                    increment_counter(
                        "http_requests_errors_total", attributes=error_attrs
                    )
                    logger.error(
                        f"HTTP Request Error: {request.method} {request.url.path}",
                        error=str(e),
                        error_type=type(e).__name__,
                        duration=duration,
                        method=request.method,
                        path=request.url.path,
                    )

                    # Update span with error info
                    span.record_exception(e)
                    span.set_status("ERROR", str(e))

                    raise


class DatabaseInstrumentation:
    """Instrumentation for database operations"""

    @staticmethod
    def instrument_sqlalchemy(engine: Engine):
        """Instrument SQLAlchemy engine for query tracing"""

        @event.listens_for(engine, "before_cursor_execute")
        def before_cursor_execute(
            conn, cursor, statement, parameters, context, executemany
        ):
            """Start tracing database query"""
            context._query_start_time = time.time()
            context._query_span_name = "database.query"

            # Start span for database operation
            span = trace_span(
                context._query_span_name,
                attributes={
                    "db.system": "postgresql",
                    "db.operation": context.execution_options.get("operation", "query"),
                    "db.statement": statement[:500],  # Truncate long statements
                    "db.query.parameters_count": len(parameters) if parameters else 0,
                },
            )

            context._query_span = span

        @event.listens_for(engine, "after_cursor_execute")
        def after_cursor_execute(
            conn, cursor, statement, parameters, context, executemany
        ):
            """Complete database query tracing"""
            if hasattr(context, "_query_start_time"):
                duration = time.time() - context._query_start_time

                # Record metrics
                record_histogram(
                    "database_query_duration_seconds",
                    duration,
                    {
                        "operation": context.execution_options.get(
                            "operation", "query"
                        ),
                        "success": "true",
                    },
                )

                increment_counter(
                    "database_queries_total",
                    attributes={
                        "operation": context.execution_options.get(
                            "operation", "query"
                        ),
                        "success": "true",
                    },
                )

                logger.debug(
                    f"Database query completed",
                    duration=duration,
                    operation=context.execution_options.get("operation", "query"),
                    statement_preview=statement[:100],
                )

        @event.listens_for(engine, "handle_error")
        def handle_error(exception_context):
            """Handle database errors"""
            exception = exception_context.original_exception
            context = exception_context.execution_context
            duration = None
            if context is not None and hasattr(context, "_query_start_time"):
                duration = time.time() - context._query_start_time

            operation = "query"
            if context is not None:
                try:
                    operation = context.execution_options.get("operation", "query")
                except AttributeError:
                    pass

            increment_counter(
                "database_queries_total",
                attributes={
                    "operation": operation,
                    "success": "false",
                    "error_type": type(exception).__name__,
                },
            )

            logger.error(
                "Database query error",
                error=str(exception),
                error_type=type(exception).__name__,
                duration=duration,
            )


class RedisInstrumentation:
    """Instrumentation for Redis operations"""

    def __init__(self, redis_client: redis.Redis):
        self.redis_client = redis_client
        self._instrument_client()

    def _instrument_client(self):
        """Instrument Redis client methods"""
        original_execute_command = self.redis_client.execute_command

        def instrumented_execute_command(*args, **kwargs):
            """Instrument Redis command execution"""
            command = args[0] if args else "unknown"
            start_time = time.time()

            with trace_span(
                "redis.command",
                attributes={
                    "redis.command": command,
                    "redis.args_count": len(args) - 1,  # Exclude command name
                },
            ) as span:
                try:
                    result = original_execute_command(*args, **kwargs)
                    duration = time.time() - start_time

                    # Record metrics
                    record_histogram(
                        "redis_command_duration_seconds",
                        duration,
                        {"command": command, "success": "true"},
                    )

                    increment_counter(
                        "redis_commands_total",
                        attributes={"command": command, "success": "true"},
                    )

                    return result

                except Exception as e:
                    duration = time.time() - start_time

                    # Record error metrics
                    increment_counter(
                        "redis_commands_total",
                        attributes={
                            "command": command,
                            "success": "false",
                            "error_type": type(e).__name__,
                        },
                    )

                    span.record_exception(e)
                    span.set_status("ERROR", str(e))

                    raise

        # Replace original method
        self.redis_client.execute_command = instrumented_execute_command


class HTTPClientInstrumentation:
    """Instrumentation for HTTP client calls"""

    @staticmethod
    def instrument_httpx_client(client: httpx.Client):
        """Instrument httpx client for outbound calls"""
        original_request = client.request

        def instrumented_request(method: str, url: str, **kwargs):
            """Instrument HTTP request"""
            start_time = time.time()
            parsed_url = httpx.URL(url)

            with trace_span(
                "http.client.request",
                attributes={
                    "http.method": method.upper(),
                    "http.url": str(parsed_url.copy_with(query=None)),
                    "http.scheme": parsed_url.scheme,
                    "http.host": parsed_url.host,
                    "http.target": str(parsed_url.path),
                },
            ) as span:
                try:
                    response = original_request(method, url, **kwargs)
                    duration = time.time() - start_time

                    # Update span with response info
                    span.set_attribute("http.status_code", response.status_code)

                    # Record metrics
                    record_histogram(
                        "http_client_request_duration_seconds",
                        duration,
                        {
                            "method": method.upper(),
                            "status_code": str(response.status_code),
                            "target_host": parsed_url.host,
                        },
                    )

                    increment_counter(
                        "http_client_requests_total",
                        attributes={
                            "method": method.upper(),
                            "status_code": str(response.status_code),
                            "target_host": parsed_url.host,
                        },
                    )

                    return response

                except Exception as e:
                    duration = time.time() - start_time

                    # Record error metrics
                    increment_counter(
                        "http_client_requests_total",
                        attributes={
                            "method": method.upper(),
                            "success": "false",
                            "error_type": type(e).__name__,
                            "target_host": parsed_url.host,
                        },
                    )

                    span.record_exception(e)
                    span.set_status("ERROR", str(e))

                    raise

        client.request = instrumented_request


def instrument_app(app: FastAPI) -> FastAPI:
    """Instrument FastAPI application with comprehensive observability"""
    # Add observability middleware
    app.add_middleware(ObservabilityMiddleware)

    # Configure logging
    from .logging import configure_logging

    configure_logging()

    # Metrics: reuse what main.py configured; configure only if nothing has.
    # OpenTelemetry keeps the first global MeterProvider it is given, so a
    # second configure_metrics() here would shut down the provider that
    # stays global, and meters taken from the global API would stop exporting.
    from .metrics import get_meter

    get_meter()

    # Configure tracing
    from .tracer import configure_tracing

    configure_tracing()

    logger.info(
        "Application instrumented with observability", service="rag-system-backend"
    )

    return app


def instrument_services(
    sql_engine: Optional[Engine] = None,
    redis_client: Optional[redis.Redis] = None,
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Instrument various services and clients"""
    instrumentation_results = {}

    # Instrument database
    if sql_engine:
        DatabaseInstrumentation.instrument_sqlalchemy(sql_engine)
        instrumentation_results["database"] = "instrumented"
        logger.info("Database instrumented for observability")

    # Instrument Redis
    if redis_client:
        redis_instrumentation = RedisInstrumentation(redis_client)
        instrumentation_results["redis"] = "instrumented"
        logger.info("Redis client instrumented for observability")

    # Instrument HTTP client
    if http_client:
        HTTPClientInstrumentation.instrument_httpx_client(http_client)
        instrumentation_results["http_client"] = "instrumented"
        logger.info("HTTP client instrumented for observability")

    return instrumentation_results


def trace_async_business_operation(
    operation_name: str,
    business_entity: Optional[str] = None,
    business_id: Optional[str] = None,
):
    """Decorator for tracing async business operations"""

    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            # Build attributes
            attributes = {
                "operation.name": operation_name,
                "operation.type": "business",
            }

            if business_entity:
                attributes["business.entity"] = business_entity
            if business_id:
                attributes["business.id"] = business_id

            async with async_trace_span(
                f"business.{operation_name}", attributes=attributes
            ):
                with track_performance(f"business_{operation_name}"):
                    try:
                        start_time = time.time()
                        result = await func(*args, **kwargs)
                        duration = time.time() - start_time

                        # Log business event
                        from .logging import log_business_event

                        log_business_event(
                            event_type=operation_name,
                            entity_type=business_entity or "unknown",
                            entity_id=business_id or "unknown",
                            action="completed",
                            details={"duration": duration},
                        )

                        return result

                    except Exception as e:
                        # Log business error
                        from .logging import log_error_with_context

                        log_error_with_context(
                            error=e,
                            context={
                                "operation": operation_name,
                                "business_entity": business_entity,
                                "business_id": business_id,
                            },
                        )
                        raise

        return wrapper

    return decorator


def trace_sync_business_operation(
    operation_name: str,
    business_entity: Optional[str] = None,
    business_id: Optional[str] = None,
):
    """Decorator for tracing sync business operations"""

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # Build attributes
            attributes = {
                "operation.name": operation_name,
                "operation.type": "business",
            }

            if business_entity:
                attributes["business.entity"] = business_entity
            if business_id:
                attributes["business.id"] = business_id

            with trace_span(f"business.{operation_name}", attributes=attributes):
                with track_performance(f"business_{operation_name}"):
                    try:
                        start_time = time.time()
                        result = func(*args, **kwargs)
                        duration = time.time() - start_time

                        # Log business event
                        from .logging import log_business_event

                        log_business_event(
                            event_type=operation_name,
                            entity_type=business_entity or "unknown",
                            entity_id=business_id or "unknown",
                            action="completed",
                            details={"duration": duration},
                        )

                        return result

                    except Exception as e:
                        # Log business error
                        from .logging import log_error_with_context

                        log_error_with_context(
                            error=e,
                            context={
                                "operation": operation_name,
                                "business_entity": business_entity,
                                "business_id": business_id,
                            },
                        )
                        raise

        return wrapper

    return decorator
