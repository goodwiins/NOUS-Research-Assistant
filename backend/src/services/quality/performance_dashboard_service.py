"""
Performance metrics dashboard service for system monitoring and visualization
"""

import asyncio
import logging
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Dict, List, Optional

from asyncpg import exceptions as asyncpg_errors
from sqlalchemy import text
from sqlalchemy.exc import (
    DBAPIError,
    DisconnectionError,
    InterfaceError,
    OperationalError,
)
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

# Try to import psutil, use fallback if not available
try:
    import psutil

    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False
    logging.warning("psutil not available, using fallback system monitoring")

from src.cache.analytics_cache import CacheTTL, analytics_key, get_analytics_cache
from src.core.database import get_async_session

logger = logging.getLogger(__name__)

# Only these mean "the metrics store is unreachable right now". Anything else
# (a wrong column, bad SQL, a TypeError) is a bug and must surface, not be
# reported as "no data" (GOO-732; same rule as GOO-653).
_TRANSIENT_DB_ERRORS = (
    OperationalError,
    InterfaceError,
    DisconnectionError,
    PoolTimeoutError,
)

# The driver-level causes of a connection failure. asyncpg raises a raw
# OSError on connect (ConnectionRefusedError, socket.gaierror for DNS) and
# asyncio.TimeoutError when the connect times out. The asyncpg classes are
# the server refusing or dropping the connection: class 08 (connection
# exception), 57P01-57P03 (shutdown / starting up) and 53300 (too many
# connections). Bad credentials (28P01) and query errors are not listed.
_CONNECTION_DRIVER_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    asyncio.TimeoutError,
    asyncpg_errors.PostgresConnectionError,
    asyncpg_errors.CannotConnectNowError,
    asyncpg_errors.AdminShutdownError,
    asyncpg_errors.CrashShutdownError,
    asyncpg_errors.TooManyConnectionsError,
)


def is_transient_db_error(exc: BaseException) -> bool:
    """True when ``exc`` means the database could not be reached.

    SQLAlchemy 2.0 lets a connect-time asyncpg error escape raw, while 2.1
    (the pinned runtime) wraps it in a plain ``DBAPIError`` that is not an
    ``OperationalError``. So a ``DBAPIError`` counts when SQLAlchemy saw a
    disconnect or when its driver cause is a connection failure; any other
    ``DBAPIError`` (a ``ProgrammingError``, bad credentials) is a bug.
    """
    if isinstance(exc, _TRANSIENT_DB_ERRORS + _CONNECTION_DRIVER_ERRORS):
        return True
    if not isinstance(exc, DBAPIError):
        return False
    if exc.connection_invalidated:
        return True
    causes = (
        exc.orig,
        getattr(exc.orig, "__cause__", None),
        getattr(exc, "driver_exception", None),
        getattr(exc.orig, "driver_exception", None),
    )
    return any(isinstance(cause, _CONNECTION_DRIVER_ERRORS) for cause in causes)


_NO_HOST_METRICS: Dict[str, Any] = {
    "cpu_usage": None,
    "memory_usage": None,
    "disk_usage": None,
    "network_io": None,
    "uptime": None,
}


def _host_metrics() -> Dict[str, Any]:
    """Real psutil readings, or None per field when psutil can't give them."""
    if not PSUTIL_AVAILABLE:
        return dict(_NO_HOST_METRICS)
    try:
        network = psutil.net_io_counters()
        return {
            # Non-blocking: the average since the previous call.
            "cpu_usage": psutil.cpu_percent(interval=None),
            "memory_usage": psutil.virtual_memory().percent,
            "disk_usage": psutil.disk_usage("/").percent,
            "network_io": {
                "bytes_sent": float(network.bytes_sent),
                "bytes_recv": float(network.bytes_recv),
                "packets_sent": float(network.packets_sent),
                "packets_recv": float(network.packets_recv),
            },
            "uptime": time.time() - psutil.boot_time(),
        }
    except (OSError, psutil.Error):
        logger.warning("Host metrics unavailable", exc_info=True)
        return dict(_NO_HOST_METRICS)


class MetricsUnavailable(Exception):
    """The metrics store could not be reached; callers report "unavailable"."""


def chart_granularity(time_range: "MetricTimeRange") -> str:
    """The bucket size ``get_metric_chart_data`` really uses for a range."""
    if time_range in (MetricTimeRange.LAST_HOUR, MetricTimeRange.LAST_24H):
        return "hour"
    if time_range == MetricTimeRange.LAST_7D:
        return "day"
    return "week"


class MetricTimeRange(Enum):
    """Time ranges for dashboard metrics"""

    LAST_HOUR = "1h"
    LAST_24H = "24h"
    LAST_7D = "7d"
    LAST_30D = "30d"
    LAST_90D = "90d"


def _overview_cache_key(
    organization_id: str, time_range: MetricTimeRange
) -> Optional[str]:
    """Analytics cache key for the overview, or None to skip the cache.

    The route passes ``str(current_user.organization_id)``, which is
    ``"None"`` for a user without an organization; such a caller is served
    uncached rather than sharing one entry with every other org-less user.
    """
    try:
        return analytics_key(
            "perf_dashboard", "overview", organization_id, time_range.value
        )
    except ValueError:
        return None


class DashboardWidgetType(Enum):
    """Types of dashboard widgets"""

    LINE_CHART = "line_chart"
    BAR_CHART = "bar_chart"
    PIE_CHART = "pie_chart"
    GAUGE = "gauge"
    TABLE = "table"
    STAT_CARD = "stat_card"
    HEATMAP = "heatmap"


class AlertLevel(Enum):
    """Alert severity levels for dashboard"""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


@dataclass
class DashboardMetric:
    """Dashboard metric data point"""

    name: str
    value: float
    unit: str
    timestamp: datetime
    trend: Optional[float] = None  # Percentage change
    status: str = "normal"  # normal, warning, critical
    threshold: Optional[float] = None


@dataclass
class SystemHealthMetrics:
    """System health metrics"""

    # None everywhere means "not measured": psutil missing or failing for the
    # host fields, the database unreachable (or no timed searches) for the rest.
    # Never a made-up 0 (GOO-732, the GOO-649/GOO-724 rule).
    cpu_usage: Optional[float]
    memory_usage: Optional[float]
    disk_usage: Optional[float]
    network_io: Optional[Dict[str, float]]
    response_time_p50: Optional[float]
    response_time_p95: Optional[float]
    # Nothing records failed searches, so there is no error rate to report (it
    # used to be a literal 0).
    error_rate: Optional[float]
    active_connections: Optional[int]
    uptime: Optional[float]
    timestamp: datetime


@dataclass
class SearchPerformanceMetrics:
    """Search performance metrics"""

    total_searches: int
    avg_response_time: Optional[float]  # None when no search was timed
    p95_response_time: float
    success_rate: float
    no_results_rate: float
    top_queries: List[Dict[str, Any]]
    search_types: List[Dict[str, Any]]
    errors: List[Dict[str, Any]]


@dataclass
class QualityMetricsSummary:
    """Quality metrics summary"""

    overall_score: float
    precision_avg: float
    recall_avg: float
    relevance_avg: float
    user_satisfaction: float
    active_alerts: int
    trends: Dict[str, float]
    top_issues: List[Dict[str, Any]]


@dataclass
class UserEngagementMetrics:
    """User engagement metrics"""

    active_users: int
    total_sessions: int
    avg_session_duration: float
    searches_per_user: float
    top_users: List[Dict[str, Any]]
    engagement_trend: str  # increasing, decreasing, stable


@dataclass
class DashboardWidget:
    """Dashboard widget configuration"""

    id: str
    title: str
    widget_type: DashboardWidgetType
    metrics: List[str]
    time_range: MetricTimeRange
    position: Dict[str, int]
    size: Dict[str, int]
    data: Optional[Dict[str, Any]] = None
    refresh_interval: int = 300  # seconds


class PerformanceDashboardService:
    """
    Service for generating performance metrics dashboard data
    """

    def __init__(self):
        self.system_monitor = SystemMonitor()

    async def get_dashboard_overview(
        self,
        organization_id: str,
        time_range: MetricTimeRange = MetricTimeRange.LAST_24H,
    ) -> Dict[str, Any]:
        """Get comprehensive dashboard overview"""

        cache = get_analytics_cache()
        cache_key = _overview_cache_key(organization_id, time_range)

        # Try Redis/in-memory cache first
        if cache_key is not None:
            try:
                cached = await cache.get(cache_key)
                if cached is not None:
                    return cached
            except Exception:
                pass  # cache miss or error — proceed to compute

        try:
            # Use a single shared DB session for the entire overview request
            # to avoid exhausting the async DB connection pool.
            async with get_async_session() as db:
                system_health = await self.get_system_health_metrics(db=db)
                search_performance = await self.get_search_performance_metrics(
                    organization_id, time_range, db=db
                )
                quality_metrics = await self.get_quality_metrics_summary(
                    organization_id, time_range, db=db
                )
                user_engagement = await self.get_user_engagement_metrics(
                    organization_id, time_range, db=db
                )
                alerts = await self.get_active_alerts(organization_id, db=db)

                overview = {
                    "timestamp": datetime.utcnow().isoformat(),
                    "time_range": time_range.value,
                    "system_health": asdict(system_health),
                    "search_performance": asdict(search_performance),
                    "quality_metrics": asdict(quality_metrics),
                    "user_engagement": asdict(user_engagement),
                    "alerts": alerts,
                }

                # Cache in Redis (3 min TTL) with in-memory fallback
                if cache_key is not None:
                    try:
                        await cache.set(
                            cache_key, overview, ttl=CacheTTL.DASHBOARD_DATA
                        )
                    except Exception:
                        pass  # non-fatal: a cache write failure must not break the endpoint

                return overview

        except Exception as exc:
            if is_transient_db_error(exc):
                # An outage is "unavailable" (503), never a 500 (GOO-750).
                logger.warning(
                    "Dashboard overview unavailable (%s)",
                    type(exc).__name__,
                    exc_info=True,
                )
                raise MetricsUnavailable() from exc
            logger.error(f"Failed to get dashboard overview: {exc}")
            raise

    async def get_system_health_metrics(
        self, db: Optional[AsyncSession] = None
    ) -> SystemHealthMetrics:
        """Get real-time system health metrics"""
        if db is None:
            async with get_async_session() as db:
                return await self.get_system_health_metrics(db=db)
        # A database failure must not throw away the real host values: an
        # unreachable database leaves only the DB-derived fields null, and any
        # other error is a bug that surfaces (no zero-filled fallback object).
        host = _host_metrics()
        db_metrics = await self._get_db_health_metrics(db=db)
        return SystemHealthMetrics(
            cpu_usage=host["cpu_usage"],
            memory_usage=host["memory_usage"],
            disk_usage=host["disk_usage"],
            network_io=host["network_io"],
            response_time_p50=db_metrics["p50"],
            response_time_p95=db_metrics["p95"],
            error_rate=db_metrics["error_rate"],
            active_connections=db_metrics["active_connections"],
            uptime=host["uptime"],
            timestamp=datetime.utcnow(),
        )

    async def get_search_performance_metrics(
        self,
        organization_id: str,
        time_range: MetricTimeRange,
        db: Optional[AsyncSession] = None,
    ) -> SearchPerformanceMetrics:
        """Get search performance metrics"""
        if db is None:
            async with get_async_session() as db:
                return await self.get_search_performance_metrics(
                    organization_id, time_range, db=db
                )
        try:
            # Calculate time range
            cutoff_date = self._get_cutoff_date(time_range)

            # Get search performance data
            search_result = await db.execute(
                text("""
                SELECT
                    COUNT(*) as total_searches,
                    AVG(search_duration_ms) as avg_response_time,
                    COUNT(CASE WHEN total_results = 0 THEN 1 END) as no_results_count,
                    0 as error_count
                FROM search_queries
                WHERE organization_id = CAST(:org_id AS UUID)
                    AND created_at >= :cutoff_date
            """),
                {"org_id": organization_id, "cutoff_date": cutoff_date},
            )
            search_data = search_result.fetchone()

            # Get response time percentiles using percentile_cont
            p95_result = await db.execute(
                text("""
                SELECT
                    percentile_cont(0.95) WITHIN GROUP (ORDER BY search_duration_ms) as p95
                FROM search_queries
                WHERE organization_id = CAST(:org_id AS UUID)
                    AND created_at >= :cutoff_date
                    AND search_duration_ms IS NOT NULL
            """),
                {"org_id": organization_id, "cutoff_date": cutoff_date},
            )
            p95_row = p95_result.fetchone()
            response_times = p95_row.p95 if p95_row else None

            # Get top queries
            top_result = await db.execute(
                text("""
                SELECT
                    query_text as query,
                    COUNT(*) as search_count,
                    AVG(search_duration_ms) as avg_response_time
                FROM search_queries
                WHERE organization_id = CAST(:org_id AS UUID)
                    AND created_at >= :cutoff_date
                GROUP BY query_text
                ORDER BY search_count DESC
                LIMIT 10
            """),
                {"org_id": organization_id, "cutoff_date": cutoff_date},
            )
            top_queries = top_result.fetchall()

            # Get search types distribution
            types_result = await db.execute(
                text("""
                SELECT
                    search_type,
                    COUNT(*) as count
                FROM search_queries
                WHERE organization_id = CAST(:org_id AS UUID)
                    AND created_at >= :cutoff_date
                GROUP BY search_type
                ORDER BY count DESC
            """),
                {"org_id": organization_id, "cutoff_date": cutoff_date},
            )
            search_types = types_result.fetchall()

            # Calculate metrics
            total_searches = search_data.total_searches or 0
            avg_response_time = (
                float(search_data.avg_response_time)
                if search_data.avg_response_time is not None
                else None
            )
            p95_response_time = float(response_times or 0)
            no_results_rate = (
                (search_data.no_results_count / total_searches)
                if total_searches > 0
                else 0
            )
            success_rate = (
                1.0 - (search_data.error_count / total_searches)
                if total_searches > 0
                else 1.0
            )

            return SearchPerformanceMetrics(
                total_searches=total_searches,
                avg_response_time=avg_response_time,
                p95_response_time=p95_response_time,
                success_rate=success_rate,
                no_results_rate=no_results_rate,
                top_queries=[
                    {
                        "query": q.query,
                        "count": q.search_count,
                        "avg_response_time": (
                            float(q.avg_response_time)
                            if q.avg_response_time is not None
                            else None
                        ),
                    }
                    for q in top_queries
                ],
                search_types=[
                    {"type": st.search_type, "count": st.count} for st in search_types
                ],
                errors=[],
            )

        except Exception as e:
            logger.error(f"Failed to get search performance metrics: {e}")
            raise

    async def get_quality_metrics_summary(
        self,
        organization_id: str,
        time_range: MetricTimeRange,
        db: Optional[AsyncSession] = None,
    ) -> QualityMetricsSummary:
        """Get quality metrics summary"""
        if db is None:
            async with get_async_session() as db:
                return await self.get_quality_metrics_summary(
                    organization_id, time_range, db=db
                )
        try:
            cutoff_date = self._get_cutoff_date(time_range)

            # Get quality metrics
            quality_result = await db.execute(
                text("""
                SELECT
                    AVG(qm.value) as avg_score,
                    qm.metric_type,
                    COUNT(*) as count
                FROM quality_metrics qm
                WHERE qm.organization_id = CAST(:org_id AS UUID)
                    AND qm.created_at >= :cutoff_date
                GROUP BY qm.metric_type
            """),
                {"org_id": organization_id, "cutoff_date": cutoff_date},
            )
            quality_data = quality_result.fetchall()

            # Calculate averages by metric type
            precision_avg = 0.0
            recall_avg = 0.0
            relevance_avg = 0.0
            user_satisfaction = 0.0

            for metric in quality_data:
                if metric.metric_type == "precision":
                    precision_avg = float(metric.avg_score or 0)
                elif metric.metric_type == "recall":
                    recall_avg = float(metric.avg_score or 0)
                elif metric.metric_type == "relevance":
                    relevance_avg = float(metric.avg_score or 0)
                elif metric.metric_type == "user_satisfaction":
                    user_satisfaction = float(metric.avg_score or 0)

            # Calculate overall score (weighted average)
            overall_score = (
                precision_avg * 0.3
                + recall_avg * 0.3
                + relevance_avg * 0.2
                + user_satisfaction * 0.2
            )

            # Get active alerts
            alerts_result = await db.execute(
                text("""
                SELECT COUNT(*) as count
                FROM quality_alerts qa
                WHERE qa.organization_id = CAST(:org_id AS UUID)
                    AND qa.status = 'active'
            """),
                {"org_id": organization_id},
            )
            active_alerts = alerts_result.scalar() or 0

            # Get trends (compare to previous period)
            previous_cutoff = cutoff_date - timedelta(
                days=self._get_days_for_range(time_range)
            )
            trends = await self._calculate_quality_trends(
                db, organization_id, cutoff_date, previous_cutoff
            )

            return QualityMetricsSummary(
                overall_score=overall_score,
                precision_avg=precision_avg,
                recall_avg=recall_avg,
                relevance_avg=relevance_avg,
                user_satisfaction=user_satisfaction,
                active_alerts=active_alerts,
                trends=trends,
                top_issues=[],
            )

        except Exception as e:
            logger.error(f"Failed to get quality metrics summary: {e}")
            raise

    async def get_user_engagement_metrics(
        self,
        organization_id: str,
        time_range: MetricTimeRange,
        db: Optional[AsyncSession] = None,
    ) -> UserEngagementMetrics:
        """Get user engagement metrics"""
        if db is None:
            async with get_async_session() as db:
                return await self.get_user_engagement_metrics(
                    organization_id, time_range, db=db
                )
        try:
            cutoff_date = self._get_cutoff_date(time_range)

            # Get user engagement data
            engagement_result = await db.execute(
                text("""
                SELECT
                    COUNT(DISTINCT sq.user_id) as active_users,
                    COUNT(DISTINCT sq.session_id) as total_sessions,
                    0 as avg_duration,
                    COUNT(sq.id) as total_searches
                FROM search_queries sq
                WHERE sq.organization_id = CAST(:org_id AS UUID)
                    AND sq.created_at >= :cutoff_date
            """),
                {"org_id": organization_id, "cutoff_date": cutoff_date},
            )
            engagement_data = engagement_result.fetchone()

            # Get top users
            top_result = await db.execute(
                text("""
                SELECT
                    u.id,
                    u.first_name,
                    u.last_name,
                    COUNT(DISTINCT sq.session_id) as session_count,
                    COUNT(sq.id) as search_count,
                    AVG(sq.search_duration_ms) as avg_response_time
                FROM users u
                LEFT JOIN search_queries sq ON u.id = sq.user_id
                WHERE u.organization_id = CAST(:org_id AS UUID)
                    AND sq.created_at >= :cutoff_date
                GROUP BY u.id, u.first_name, u.last_name
                ORDER BY search_count DESC
                LIMIT 10
            """),
                {"org_id": organization_id, "cutoff_date": cutoff_date},
            )
            top_users = top_result.fetchall()

            # Calculate metrics
            active_users = engagement_data.active_users or 0
            total_sessions = engagement_data.total_sessions or 0
            avg_session_duration = float(engagement_data.avg_duration or 0)
            total_searches = engagement_data.total_searches or 0
            searches_per_user = total_searches / active_users if active_users > 0 else 0

            # Determine engagement trend (reuse the same session)
            engagement_trend = await self._calculate_engagement_trend(
                db, organization_id, cutoff_date, time_range
            )

            return UserEngagementMetrics(
                active_users=active_users,
                total_sessions=total_sessions,
                avg_session_duration=avg_session_duration,
                searches_per_user=searches_per_user,
                top_users=[
                    {
                        "user_id": str(u.id),
                        "name": f"{u.first_name} {u.last_name}",
                        "session_count": u.session_count,
                        "search_count": u.search_count,
                        "avg_response_time": (
                            float(u.avg_response_time)
                            if u.avg_response_time is not None
                            else None
                        ),
                    }
                    for u in top_users
                ],
                engagement_trend=engagement_trend,
            )

        except Exception as e:
            logger.error(f"Failed to get user engagement metrics: {e}")
            raise

    async def get_active_alerts(
        self, organization_id: str, db: Optional[AsyncSession] = None
    ) -> List[Dict[str, Any]]:
        """Get active alerts for the organization"""
        if db is None:
            async with get_async_session() as db:
                return await self.get_active_alerts(organization_id, db=db)
        try:
            result = await db.execute(
                text("""
                SELECT
                    qa.id,
                    qa.severity,
                    qa.title,
                    qa.message,
                    qa.created_at,
                    qa.metric_id,
                    qm.metric_type,
                    qm.value as current_value
                FROM quality_alerts qa
                LEFT JOIN quality_metrics qm ON qa.metric_id = qm.id
                WHERE qa.organization_id = CAST(:org_id AS UUID)
                    AND qa.status = 'active'
                ORDER BY qa.severity DESC, qa.created_at DESC
                LIMIT 50
            """),
                {"org_id": organization_id},
            )
            alerts = result.fetchall()

            return [
                {
                    "id": str(alert.id),
                    "severity": alert.severity,
                    "title": alert.title,
                    "message": alert.message,
                    "created_at": alert.created_at.isoformat(),
                    "metric_type": alert.metric_type,
                    "current_value": float(alert.current_value or 0),
                }
                for alert in alerts
            ]

        except Exception as e:
            logger.error(f"Failed to get active alerts: {e}")
            return []

    async def get_metric_chart_data(
        self,
        organization_id: str,
        metric_name: str,
        time_range: MetricTimeRange,
        granularity: str = "hour",
    ) -> List[Dict[str, Any]]:
        """Get time-series data for metric charts.

        The bucket size follows ``time_range`` (``chart_granularity``); the
        ``granularity`` argument is ignored, so callers must report
        ``chart_granularity(time_range)``, not what they asked for.

        Raises ``MetricsUnavailable`` when the database cannot be reached, so
        an outage is never shown as an empty chart. Any other error is a bug
        and propagates.
        """
        try:
            return await self._metric_chart_rows(
                organization_id, metric_name, time_range
            )
        except Exception as exc:
            if not is_transient_db_error(exc):
                raise
            logger.warning(
                "Metric chart data unavailable (%s)",
                type(exc).__name__,
                exc_info=True,
            )
            raise MetricsUnavailable() from exc

    async def _metric_chart_rows(
        self, organization_id: str, metric_name: str, time_range: MetricTimeRange
    ) -> List[Dict[str, Any]]:
        async with get_async_session() as db:
            cutoff_date = self._get_cutoff_date(time_range)
            granularity = chart_granularity(time_range)

            # Get aggregated metric data
            if metric_name == "search_volume":
                result = await db.execute(
                    text(  # nosec: B608 - granularity constrained to enum-derived literal values
                        f"""
                    SELECT
                        DATE_TRUNC('{granularity}', created_at) as period,
                        COUNT(id) as value
                    FROM search_queries
                    WHERE organization_id = CAST(:org_id AS UUID)
                        AND created_at >= :cutoff_date
                    GROUP BY period
                    ORDER BY period
                """
                    ),
                    {"org_id": organization_id, "cutoff_date": cutoff_date},
                )
            elif metric_name == "response_time":
                result = await db.execute(
                    text(  # nosec: B608 - granularity constrained to enum-derived literal values
                        f"""
                    SELECT
                        DATE_TRUNC('{granularity}', created_at) as period,
                        AVG(search_duration_ms) as value
                    FROM search_queries
                    WHERE organization_id = CAST(:org_id AS UUID)
                        AND created_at >= :cutoff_date
                        AND search_duration_ms IS NOT NULL
                    GROUP BY period
                    ORDER BY period
                """
                    ),
                    {"org_id": organization_id, "cutoff_date": cutoff_date},
                )
            elif metric_name == "quality_score":
                result = await db.execute(
                    text(  # nosec: B608 - granularity constrained to enum-derived literal values
                        f"""
                    SELECT
                        DATE_TRUNC('{granularity}', qm.created_at) as period,
                        AVG(qm.value) as value
                    FROM quality_metrics qm
                    WHERE qm.organization_id = CAST(:org_id AS UUID)
                        AND qm.created_at >= :cutoff_date
                        AND qm.metric_type = 'relevance'
                    GROUP BY period
                    ORDER BY period
                """
                    ),
                    {"org_id": organization_id, "cutoff_date": cutoff_date},
                )
            else:
                # Default to system metrics
                result = await db.execute(
                    text(  # nosec: B608 - granularity constrained to enum-derived literal values
                        f"""
                    SELECT
                        DATE_TRUNC('{granularity}', sm.created_at) as period,
                        AVG(sm.metric_value) as value
                    FROM system_metrics sm
                    WHERE sm.organization_id = CAST(:org_id AS UUID)
                        AND sm.created_at >= :cutoff_date
                        AND sm.metric_name = :metric_name
                    GROUP BY period
                    ORDER BY period
                """
                    ),
                    {
                        "org_id": organization_id,
                        "cutoff_date": cutoff_date,
                        "metric_name": metric_name,
                    },
                )

            data = result.fetchall()

            return [
                {
                    "timestamp": row.period.isoformat(),
                    "value": float(row.value or 0),
                }
                for row in data
            ]

    async def create_dashboard_widgets(
        self, organization_id: str, widget_configs: List[Dict[str, Any]]
    ) -> List[DashboardWidget]:
        """Create dashboard widgets with data"""

        widgets = []
        # One request may ask for the same series in several widgets. Keep
        # query results local to this call so no data crosses tenant requests.
        query_cache: Dict[tuple[str, str, str], Any] = {}

        for config in widget_configs:
            try:
                # Get widget data based on type and metrics
                widget_data = await self._get_widget_data(
                    organization_id, config, query_cache=query_cache
                )

                widget = DashboardWidget(
                    id=config.get("id", str(uuid.uuid4())),
                    title=config["title"],
                    widget_type=DashboardWidgetType(config["widget_type"]),
                    metrics=config["metrics"],
                    time_range=MetricTimeRange(config["time_range"]),
                    position=config["position"],
                    size=config["size"],
                    data=widget_data,
                    refresh_interval=config.get("refresh_interval", 300),
                )

                widgets.append(widget)

            except MetricsUnavailable:
                # An outage is not "this widget has no data": fail the
                # request so the client shows unavailable.
                raise
            except Exception as e:
                logger.error(
                    f"Failed to create widget {config.get('title', 'unknown')}: {e}"
                )
                continue

        return widgets

    async def _get_widget_data(
        self,
        organization_id: str,
        config: Dict[str, Any],
        *,
        query_cache: Optional[Dict[tuple[str, str, str], Any]] = None,
    ) -> Dict[str, Any]:
        """Get data for a specific widget"""

        widget_type = config["widget_type"]
        metrics = config["metrics"]
        time_range = MetricTimeRange(config["time_range"])
        cache = query_cache if query_cache is not None else {}

        async def chart(metric_name: str) -> Any:
            key = ("chart", metric_name, time_range.value)
            if key in cache:
                cached = cache[key]
                if isinstance(cached, Exception):
                    raise cached
                return cached
            try:
                data = await self.get_metric_chart_data(
                    organization_id, metric_name, time_range
                )
            except Exception as exc:
                cache[key] = exc
                raise
            cache[key] = data
            return data

        if widget_type == "stat_card":
            # Single metric value with trend
            metric_name = metrics[0]
            chart_data = await chart(metric_name)

            if chart_data:
                current_value = chart_data[-1]["value"]
                previous_value = (
                    chart_data[-2]["value"] if len(chart_data) > 1 else current_value
                )
                trend = (
                    ((current_value - previous_value) / previous_value * 100)
                    if previous_value != 0
                    else 0
                )
            else:
                current_value = 0
                trend = 0

            return {
                "current_value": current_value,
                "trend": trend,
                "data_points": chart_data,
            }

        elif widget_type in ["line_chart", "bar_chart"]:
            # Time series data
            all_data = {}
            for metric in metrics:
                chart_data = await chart(metric)
                all_data[metric] = chart_data

            return {"series": all_data}

        elif widget_type == "pie_chart":
            # Distribution data
            if metrics[0] == "search_types":
                key = ("pie", "search_types", time_range.value)
                if key in cache:
                    return cache[key]
                async with get_async_session() as db:
                    cutoff_date = self._get_cutoff_date(time_range)
                    result = await db.execute(
                        text("""
                        SELECT
                            search_type,
                            COUNT(*) as count
                        FROM search_queries
                        WHERE organization_id = CAST(:org_id AS UUID)
                            AND created_at >= :cutoff_date
                        GROUP BY search_type
                        ORDER BY count DESC
                    """),
                        {"org_id": organization_id, "cutoff_date": cutoff_date},
                    )
                    data = result.fetchall()

                    result = {
                        "labels": [row.search_type for row in data],
                        "values": [row.count for row in data],
                    }
                    cache[key] = result
                    return result

        elif widget_type == "table":
            # Tabular data
            if metrics[0] == "top_queries":
                key = ("table", "top_queries", time_range.value)
                if key in cache:
                    return cache[key]
                search_performance = await self.get_search_performance_metrics(
                    organization_id, time_range
                )
                result = {"rows": search_performance.top_queries}
                cache[key] = result
                return result

        return {"data": []}

    def _get_cutoff_date(self, time_range: MetricTimeRange) -> datetime:
        """Get cutoff date for time range"""

        now = datetime.utcnow()

        if time_range == MetricTimeRange.LAST_HOUR:
            return now - timedelta(hours=1)
        elif time_range == MetricTimeRange.LAST_24H:
            return now - timedelta(days=1)
        elif time_range == MetricTimeRange.LAST_7D:
            return now - timedelta(days=7)
        elif time_range == MetricTimeRange.LAST_30D:
            return now - timedelta(days=30)
        else:  # LAST_90D
            return now - timedelta(days=90)

    def _get_days_for_range(self, time_range: MetricTimeRange) -> int:
        """Get number of days for time range"""

        mapping = {
            MetricTimeRange.LAST_HOUR: 0,
            MetricTimeRange.LAST_24H: 1,
            MetricTimeRange.LAST_7D: 7,
            MetricTimeRange.LAST_30D: 30,
            MetricTimeRange.LAST_90D: 90,
        }
        return mapping[time_range]

    async def _get_db_health_metrics(
        self, db: Optional[AsyncSession] = None
    ) -> Dict[str, Any]:
        """Fetch response times, error rate, and active connections in a single session."""
        if db is None:
            async with get_async_session() as db:
                return await self._get_db_health_metrics(db=db)
        try:
            rt_result = await db.execute(text("""
                    SELECT
                        percentile_cont(0.5) WITHIN GROUP (ORDER BY search_duration_ms) as p50,
                        percentile_cont(0.95) WITHIN GROUP (ORDER BY search_duration_ms) as p95
                    FROM search_queries
                    WHERE created_at >= NOW() - INTERVAL '1 hour'
                        AND search_duration_ms IS NOT NULL
                """))
            rt_row = rt_result.fetchone()

            conn_result = await db.execute(text("""
                    SELECT COUNT(DISTINCT session_id) as active_sessions
                    FROM search_sessions
                    WHERE start_time >= NOW() - INTERVAL '30 minutes'
                        AND end_time IS NULL
                """))
            conn_row = conn_result.fetchone()

            # No timed search in the window: no percentile (not 0 ms).
            p50 = float(rt_row.p50) if rt_row and rt_row.p50 is not None else None
            p95 = float(rt_row.p95) if rt_row and rt_row.p95 is not None else None
            active_connections = conn_row.active_sessions or 0 if conn_row else 0

            return {
                "p50": p50,
                "p95": p95,
                # No measurement: nothing records failed searches. The old
                # query divided a literal 0 by the search count.
                "error_rate": None,
                "active_connections": active_connections,
            }

        except Exception as exc:
            if not is_transient_db_error(exc):
                raise
            logger.warning(
                "DB health metrics unavailable (%s)", type(exc).__name__, exc_info=True
            )
            return {
                "p50": None,
                "p95": None,
                "error_rate": None,
                "active_connections": None,
            }

    async def _calculate_quality_trends(
        self,
        db,
        organization_id: str,
        current_cutoff: datetime,
        previous_cutoff: datetime,
    ) -> Dict[str, float]:
        """Calculate quality metric trends. Accepts an existing async session."""

        try:
            # Current period metrics
            current_result = await db.execute(
                text("""
                SELECT
                    metric_type,
                    AVG(value) as avg_value
                FROM quality_metrics
                WHERE organization_id = CAST(:org_id AS UUID)
                    AND measured_at >= :cutoff_date
                GROUP BY metric_type
            """),
                {"org_id": organization_id, "cutoff_date": current_cutoff},
            )
            current_metrics = current_result.fetchall()

            # Previous period metrics
            previous_result = await db.execute(
                text("""
                SELECT
                    metric_type,
                    AVG(value) as avg_value
                FROM quality_metrics
                WHERE organization_id = CAST(:org_id AS UUID)
                    AND measured_at >= :prev_cutoff
                    AND measured_at < :current_cutoff
                GROUP BY metric_type
            """),
                {
                    "org_id": organization_id,
                    "prev_cutoff": previous_cutoff,
                    "current_cutoff": current_cutoff,
                },
            )
            previous_metrics = previous_result.fetchall()

            # Calculate trends
            current_by_type = {
                m.metric_type: float(m.avg_value or 0) for m in current_metrics
            }
            previous_by_type = {
                m.metric_type: float(m.avg_value or 0) for m in previous_metrics
            }

            trends = {}
            for metric_type, current_value in current_by_type.items():
                previous_value = previous_by_type.get(metric_type, current_value)
                if previous_value != 0:
                    trend = ((current_value - previous_value) / previous_value) * 100
                else:
                    trend = 0.0
                trends[metric_type] = trend

            return trends

        except Exception as e:
            logger.error(f"Failed to calculate quality trends: {e}")
            return {}

    async def _calculate_engagement_trend(
        self,
        db,
        organization_id: str,
        cutoff_date: datetime,
        time_range: MetricTimeRange,
    ) -> str:
        """Calculate engagement trend. Accepts an existing async session."""

        try:
            # Current period
            current_result = await db.execute(
                text("""
                SELECT COUNT(DISTINCT user_id) as active_users
                FROM search_queries
                WHERE organization_id = CAST(:org_id AS UUID)
                    AND created_at >= :cutoff_date
            """),
                {"org_id": organization_id, "cutoff_date": cutoff_date},
            )
            current_data = current_result.fetchone()

            # Previous period (same duration)
            days = self._get_days_for_range(time_range)
            prev_cutoff = cutoff_date - timedelta(days=days)

            previous_result = await db.execute(
                text("""
                SELECT COUNT(DISTINCT user_id) as active_users
                FROM search_queries
                WHERE organization_id = CAST(:org_id AS UUID)
                    AND created_at >= :prev_cutoff
                    AND created_at < :cutoff_date
            """),
                {
                    "org_id": organization_id,
                    "prev_cutoff": prev_cutoff,
                    "cutoff_date": cutoff_date,
                },
            )
            previous_data = previous_result.fetchone()

            current_users = current_data.active_users or 0
            previous_users = previous_data.active_users or 0

            if current_users > previous_users * 1.1:
                return "increasing"
            elif current_users < previous_users * 0.9:
                return "decreasing"
            else:
                return "stable"

        except Exception as e:
            logger.error(f"Failed to calculate engagement trend: {e}")
            return "stable"


class SystemMonitor:
    """System monitoring utilities"""

    def __init__(self):
        self.last_network_stats = None

    def get_network_speed(self) -> Dict[str, float]:
        """Get network speed in bytes per second"""
        if not PSUTIL_AVAILABLE:
            return {"bytes_sent_per_sec": 0, "bytes_recv_per_sec": 0}

        current_stats = psutil.net_io_counters()

        if self.last_network_stats:
            time_delta = time.time() - self.last_network_stats["timestamp"]
            if time_delta > 0:
                bytes_sent_per_sec = (
                    current_stats.bytes_sent - self.last_network_stats["bytes_sent"]
                ) / time_delta
                bytes_recv_per_sec = (
                    current_stats.bytes_recv - self.last_network_stats["bytes_recv"]
                ) / time_delta

                self.last_network_stats = {
                    "bytes_sent": current_stats.bytes_sent,
                    "bytes_recv": current_stats.bytes_recv,
                    "timestamp": time.time(),
                }

                return {
                    "bytes_sent_per_sec": bytes_sent_per_sec,
                    "bytes_recv_per_sec": bytes_recv_per_sec,
                }

        self.last_network_stats = {
            "bytes_sent": current_stats.bytes_sent,
            "bytes_recv": current_stats.bytes_recv,
            "timestamp": time.time(),
        }

        return {"bytes_sent_per_sec": 0, "bytes_recv_per_sec": 0}


# Global service instance
performance_dashboard_service = PerformanceDashboardService()
