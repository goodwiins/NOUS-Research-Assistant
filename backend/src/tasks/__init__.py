"""
Celery tasks for background processing

Importing this package binds the Celery app and nothing else. The bind matters:
several task modules register on ``celery.current_app``, so the app must exist
before any of them is imported, or their tasks publish to Celery's default
broker. The task modules themselves are listed in the app's ``include=`` and
loaded by the worker and beat at start; importing them here made every
``src.tasks.enqueue`` user in the web process load them too (GOO-1181).
"""

from .celery_app import celery_app

__all__ = ["celery_app"]
