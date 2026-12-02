"""
Quality API routes for metrics, recommendations, user behavior, and performance
"""

from .performance_dashboard import router as performance_dashboard_router
from .quality_metrics import router as quality_metrics_router
from .quality_recommendations import router as quality_recommendations_router
from .user_behavior import router as user_behavior_router

__all__ = [
    "quality_metrics_router",
    "quality_recommendations_router",
    "user_behavior_router",
    "performance_dashboard_router",
]
