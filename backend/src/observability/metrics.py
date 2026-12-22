"""
OpenTelemetry metrics configuration for custom business and system metrics

Provides comprehensive metrics collection including:
- System performance metrics (CPU, memory, latency)
- Business metrics (RAG quality scores, user engagement)
- Database operation metrics
- File processing pipeline metrics
- Search performance metrics
- Custom SLI/SLO tracking
"""

import os
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import structlog
from opentelemetry import metrics
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.metrics import Counter, Histogram, ObservableGauge, UpDownCounter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import (
    DEPLOYMENT_ENVIRONMENT,
    SERVICE_NAME,
    SERVICE_VERSION,
    Resource,
)

from .config import config

logger = structlog.get_logger(__name__)

# Global meter and metrics instances
_meter = None
# The provider configure_metrics() built last. A later call shuts it down so
# only one PrometheusMetricReader stays registered on the prometheus_client
# REGISTRY: two readers each emit a ``target_info`` family, and Prometheus
# rejects a scrape that repeats a metric family (GOO-451).
_meter_provider: Optional[MeterProvider] = None

HISTOGRAM = "histogram"
COUNTER = "counter"
UPDOWN_COUNTER = "updown_counter"


@dataclass
class MetricConfig:
    """Configuration for metric creation"""

    name: str
    description: str
    unit: str = ""
    enabled: bool = True
    # Explicit instrument type. None keeps the legacy name-based guess for
    # existing configs; set it whenever the name is ambiguous (e.g. *_count
    # recorded as a histogram).
    kind: Optional[str] = None


def _active_meter() -> metrics.Meter:
    """The configured meter, or the OTel global (proxy) meter before
    ``configure_metrics()`` ran (Celery workers, scripts). Proxy instruments
    forward to the real provider once one is set, and are no-ops otherwise."""
    return _meter if _meter is not None else metrics.get_meter(__name__)


class MetricsRegistry:
    """Registry for managing all application metrics"""

    def __init__(self):
        self.histograms: Dict[str, Histogram] = {}
        self.counters: Dict[str, Counter] = {}
        self.updown_counters: Dict[str, UpDownCounter] = {}
        self.gauges: Dict[str, ObservableGauge] = {}
        self._lock = threading.Lock()

    def create_histogram(self, config: MetricConfig) -> Histogram:
        """Create or get a histogram metric"""
        with self._lock:
            if config.name not in self.histograms:
                self.histograms[config.name] = _active_meter().create_histogram(
                    name=config.name, description=config.description, unit=config.unit
                )
            return self.histograms[config.name]

    def create_counter(self, config: MetricConfig) -> Counter:
        """Create or get a counter metric"""
        with self._lock:
            if config.name not in self.counters:
                self.counters[config.name] = _active_meter().create_counter(
                    name=config.name, description=config.description, unit=config.unit
                )
            return self.counters[config.name]

    def create_updown_counter(self, config: MetricConfig) -> UpDownCounter:
        """Create or get an up-down counter metric"""
        with self._lock:
            if config.name not in self.updown_counters:
                self.updown_counters[
                    config.name
                ] = _active_meter().create_up_down_counter(
                    name=config.name, description=config.description, unit=config.unit
                )
            return self.updown_counters[config.name]

    def create_gauge(self, config: MetricConfig, callback) -> ObservableGauge:
        """Create or get an observable gauge metric"""
        with self._lock:
            if config.name not in self.gauges:
                self.gauges[config.name] = _active_meter().create_observable_gauge(
                    name=config.name,
                    description=config.description,
                    unit=config.unit,
                    callbacks=[callback],
                )
            return self.gauges[config.name]

    def kind_of(self, name: str) -> Optional[str]:
        if name in self.histograms:
            return HISTOGRAM
        if name in self.counters:
            return COUNTER
        if name in self.updown_counters:
            return UPDOWN_COUNTER
        return None


# Usable from import time: before configure_metrics() this was a plain dict,
# so ``.histograms`` raised AttributeError and callers swallowed every metric.
_metrics_registry = MetricsRegistry()
_reported_kind_conflicts: set = set()


def _instrument(name: str, kind: str) -> Any:
    """Get or create the instrument ``name`` of ``kind``.

    Unregistered names used to be dropped silently, so every metric outside
    the default list (HTTP errors, Redis, httpx, SLO, track_performance) was
    never emitted. A name already registered as a different kind is not
    re-created (OTel would emit a conflicting duplicate); it is logged once.
    """
    existing = _metrics_registry.kind_of(name)
    if existing is not None and existing != kind:
        if name not in _reported_kind_conflicts:
            _reported_kind_conflicts.add(name)
            logger.warning(
                "metric_kind_conflict", metric=name, registered=existing, used=kind
            )
        return None
    config = MetricConfig(name=name, description=name)
    if kind == HISTOGRAM:
        return _metrics_registry.create_histogram(config)
    if kind == COUNTER:
        return _metrics_registry.create_counter(config)
    return _metrics_registry.create_updown_counter(config)


def configure_metrics() -> metrics.Meter:
    """Configure OpenTelemetry metrics with Prometheus and OTLP exporters"""
    global _meter, _metrics_registry, _meter_provider

    # main.py and instrument_app() both call this. Shutting the previous
    # provider down unregisters its PrometheusMetricReader from REGISTRY.
    if _meter_provider is not None:
        _meter_provider.shutdown()
        _meter_provider = None

    # Set up resource attributes
    resource = Resource.create(
        {
            SERVICE_NAME: config.otel_service_name,
            SERVICE_VERSION: config.otel_service_version,
            DEPLOYMENT_ENVIRONMENT: config.otel_environment,
            "service.instance.id": os.environ.get("HOSTNAME", "unknown"),
        }
    )

    # Configure Prometheus exporter for scraping — the primary metrics path.
    prometheus_reader = PrometheusMetricReader()
    metric_readers = [prometheus_reader]

    # Only add the OTLP push reader when explicitly enabled AND a collector is
    # reachable. Without this guard, environments with no collector (rag-dev,
    # CI) make the gRPC exporter log an ERROR and retry every 15s forever.
    if config.otel_exporter_otlp_enabled:
        otlp_exporter = OTLPMetricExporter(
            endpoint=config.otel_exporter_otlp_endpoint,
            insecure=True,
        )
        metric_readers.append(
            PeriodicExportingMetricReader(
                exporter=otlp_exporter,
                export_interval_millis=15000,  # 15 seconds
            )
        )
    else:
        logger.info(
            "otlp_metric_export_disabled",
            otel_exporter_otlp_enabled=False,
            export_mode="prometheus_scrape_only",
        )

    # Create meter provider
    meter_provider = MeterProvider(resource=resource, metric_readers=metric_readers)
    _meter_provider = meter_provider

    # Set as global meter provider
    metrics.set_meter_provider(meter_provider)

    # Create and store meter
    _meter = meter_provider.get_meter(__name__)
    _metrics_registry = MetricsRegistry()

    # Initialize default metrics
    initialize_default_metrics()

    return _meter


def get_meter() -> metrics.Meter:
    """Get the meter instance"""
    if _meter is None:
        configure_metrics()
    return _meter


def initialize_default_metrics():
    """Initialize default application metrics"""

    # HTTP Request Metrics
    create_metrics(
        [
            MetricConfig(
                name="http_requests_total",
                description="Total number of HTTP requests",
                unit="requests",
            ),
            MetricConfig(
                name="http_request_duration_seconds",
                description="HTTP request duration in seconds",
                unit="seconds",
            ),
            MetricConfig(
                name="http_requests_active",
                description="Number of active HTTP requests",
                unit="requests",
            ),
        ]
    )

    # Database Metrics
    create_metrics(
        [
            MetricConfig(
                name="database_connections_active",
                description="Number of active database connections",
                unit="connections",
            ),
            MetricConfig(
                name="database_query_duration_seconds",
                description="Database query duration in seconds",
                unit="seconds",
            ),
            MetricConfig(
                name="database_queries_total",
                description="Total number of database queries",
                unit="queries",
            ),
        ]
    )

    # Search Performance Metrics
    create_metrics(
        [
            MetricConfig(
                name="search_requests_total",
                description="Total number of search requests",
                unit="requests",
            ),
            MetricConfig(
                name="search_duration_seconds",
                description="Search request duration in seconds",
                unit="seconds",
            ),
            MetricConfig(
                name="search_results_count",
                description="Number of search results returned",
                unit="results",
                kind=HISTOGRAM,
            ),
        ]
    )

    # RAG Quality Metrics
    create_metrics(
        [
            MetricConfig(
                name="rag_do_kb_read_total",
                description=(
                    "DO KB primary-read outcomes on the RAG path, labeled by "
                    "`outcome` (success, do_kb_empty, do_kb_low_relevance, "
                    "do_kb_error_404, do_kb_error_other, do_kb_timeout, "
                    "do_kb_ownership_unverifiable, project_scope_empty, "
                    "fallback_used). A rising do_kb_error_404 means a KB was "
                    "deleted on DO's side and retrieval has silently "
                    "degraded. do_kb_low_relevance means chunks came back "
                    "but every one was below the relevance floor — distinct "
                    "from do_kb_empty (KB returned nothing at all). "
                    "do_kb_ownership_unverifiable means the project-ownership "
                    "check errored (DB blip) — the primary read aborts "
                    "rather than risk widening scope to org-wide."
                ),
                unit="reads",
            ),
            MetricConfig(
                name="rag_do_kb_cohere_rerank_total",
                description=(
                    "DO KB Cohere rerank outcomes labeled by `outcome` "
                    "(disabled, timeout_or_error, invalid_result, success)."
                ),
                unit="reranks",
            ),
            MetricConfig(
                name="do_kb_ingest_total",
                description=(
                    "DO KB document ingest/sync outcomes, labeled by `status` "
                    "(ok, provision_failed, provision_error, skipped_no_source, "
                    "add_data_source_failed, persist_failed, "
                    "indexing_kick_failed, unsynced). Rising non-ok statuses "
                    "mean documents are silently not reaching the org's KB."
                ),
                unit="documents",
            ),
            MetricConfig(
                name="rag_answer_relevancy_score",
                description="RAG answer relevancy score",
                unit="score",
            ),
            MetricConfig(
                name="rag_faithfulness_score",
                description="RAG faithfulness score",
                unit="score",
            ),
            MetricConfig(
                name="rag_contextual_relevancy_score",
                description="RAG contextual relevancy score",
                unit="score",
            ),
        ]
    )

    # File Processing Metrics
    create_metrics(
        [
            MetricConfig(
                name="file_processing_duration_seconds",
                description="File processing duration in seconds",
                unit="seconds",
            ),
            MetricConfig(
                name="file_processing_total",
                description="Total number of files processed",
                unit="files",
            ),
            MetricConfig(
                name="file_processing_errors_total",
                description="Total number of file processing errors",
                unit="errors",
            ),
        ]
    )

    # System Resource Metrics
    create_metrics(
        [
            MetricConfig(
                name="system_cpu_usage_percent",
                description="System CPU usage percentage",
                unit="percent",
            ),
            MetricConfig(
                name="system_memory_usage_bytes",
                description="System memory usage in bytes",
                unit="bytes",
            ),
            MetricConfig(
                name="system_disk_usage_bytes",
                description="System disk usage in bytes",
                unit="bytes",
            ),
        ]
    )


def create_metrics(configs: List[MetricConfig]) -> Dict[str, Any]:
    """Create multiple metrics from configuration list"""
    metrics_dict = {}

    for metric_config in configs:
        if metric_config.enabled:
            if metric_config.kind == HISTOGRAM:
                metric = _metrics_registry.create_histogram(metric_config)
            elif metric_config.kind == COUNTER:
                metric = _metrics_registry.create_counter(metric_config)
            elif metric_config.kind == UPDOWN_COUNTER:
                metric = _metrics_registry.create_updown_counter(metric_config)
            elif "duration" in metric_config.name or "latency" in metric_config.name:
                metric = _metrics_registry.create_histogram(metric_config)
            elif "total" in metric_config.name or "count" in metric_config.name:
                metric = _metrics_registry.create_counter(metric_config)
            elif "active" in metric_config.name or "current" in metric_config.name:
                metric = _metrics_registry.create_updown_counter(metric_config)
            else:
                metric = _metrics_registry.create_histogram(metric_config)

            metrics_dict[metric_config.name] = metric

    return metrics_dict


def record_histogram(
    metric_name: str, value: float, attributes: Optional[Dict[str, str]] = None
):
    """Record a histogram metric value"""
    histogram = _instrument(metric_name, HISTOGRAM)
    if histogram is not None:
        if attributes:
            histogram.record(value, attributes)
        else:
            histogram.record(value)


def increment_counter(
    metric_name: str, value: int = 1, attributes: Optional[Dict[str, str]] = None
):
    """Increment a counter metric"""
    counter = _instrument(metric_name, COUNTER)
    if counter is not None:
        if attributes:
            counter.add(value, attributes)
        else:
            counter.add(value)


def increment_updown_counter(
    metric_name: str, value: int = 1, attributes: Optional[Dict[str, str]] = None
):
    """Increment an up-down counter metric"""
    counter = _instrument(metric_name, UPDOWN_COUNTER)
    if counter is not None:
        if attributes:
            counter.add(value, attributes)
        else:
            counter.add(value)


class PerformanceTracker:
    """Track performance metrics for operations"""

    def __init__(self, operation_name: str):
        self.operation_name = operation_name
        self.start_time = None

    def start(self):
        """Start tracking operation"""
        self.start_time = time.time()
        return self

    def record(self, attributes: Optional[Dict[str, str]] = None):
        """Record operation completion"""
        if self.start_time:
            duration = time.time() - self.start_time
            metric_name = f"{self.operation_name}_duration_seconds"
            record_histogram(metric_name, duration, attributes)

            # Also increment operation counter
            counter_name = f"{self.operation_name}_total"
            increment_counter(counter_name, attributes=attributes)

    def record_error(
        self, error_type: str, attributes: Optional[Dict[str, str]] = None
    ):
        """Record operation error"""
        base_attrs = {"error_type": error_type}
        if attributes:
            base_attrs.update(attributes)

        counter_name = f"{self.operation_name}_errors_total"
        increment_counter(counter_name, attributes=base_attrs)

    def __enter__(self):
        """Context manager entry"""
        return self.start()

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit"""
        if exc_type:
            self.record_error(exc_type.__name__)
        else:
            self.record()


def track_performance(operation_name: str) -> PerformanceTracker:
    """Create a performance tracker for an operation"""
    return PerformanceTracker(operation_name)


def record_rag_metrics(
    answer_relevancy: float,
    faithfulness: float,
    contextual_relevancy: float,
    attributes: Optional[Dict[str, str]] = None,
):
    """Record RAG quality metrics"""
    base_attrs = attributes or {}

    record_histogram("rag_answer_relevancy_score", answer_relevancy, base_attrs)
    record_histogram("rag_faithfulness_score", faithfulness, base_attrs)
    record_histogram("rag_contextual_relevancy_score", contextual_relevancy, base_attrs)

    # Check SLO compliance
    slo_attributes = base_attrs.copy()
    slo_attributes["slo_met"] = str(answer_relevancy > 0.7)
    increment_counter("rag_answer_relevancy_slo_total", attributes=slo_attributes)

    slo_attributes["slo_met"] = str(faithfulness > 0.9)
    increment_counter("rag_faithfulness_slo_total", attributes=slo_attributes)

    slo_attributes["slo_met"] = str(contextual_relevancy > 0.7)
    increment_counter("rag_contextual_relevancy_slo_total", attributes=slo_attributes)


def record_search_metrics(
    query: str,
    result_count: int,
    duration: float,
    search_type: str,
    attributes: Optional[Dict[str, str]] = None,
):
    """Record search operation metrics"""
    base_attrs = {
        "search_type": search_type,
        "query_length": str(len(query)),
    }
    if attributes:
        base_attrs.update(attributes)

    increment_counter("search_requests_total", attributes=base_attrs)
    record_histogram("search_duration_seconds", duration, base_attrs)
    record_histogram("search_results_count", result_count, base_attrs)


def record_file_processing_metrics(
    file_type: str,
    file_size: int,
    duration: float,
    success: bool,
    attributes: Optional[Dict[str, str]] = None,
):
    """Record file processing metrics"""
    base_attrs = {
        "file_type": file_type,
        "success": str(success),
    }
    if attributes:
        base_attrs.update(attributes)

    # File size categories
    if file_size < 1024 * 1024:  # < 1MB
        size_category = "small"
    elif file_size < 10 * 1024 * 1024:  # < 10MB
        size_category = "medium"
    else:
        size_category = "large"

    base_attrs["size_category"] = size_category

    record_histogram("file_processing_duration_seconds", duration, base_attrs)
    increment_counter("file_processing_total", attributes=base_attrs)

    if not success:
        increment_counter("file_processing_errors_total", attributes=base_attrs)
