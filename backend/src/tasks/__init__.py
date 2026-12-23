"""
Celery tasks for background processing

Importing this package creates the Celery app and loads no task module. The app
lists the task modules in ``include=``; the worker and beat load them at start.
Importing them here made every ``src.tasks.enqueue`` user in the web process
load them too (GOO-1181).

A task module must register on ``celery_app`` from ``src.tasks.celery_app``,
never on ``celery.current_app`` or ``shared_task``. Creating the app makes it
current only for the thread that imports it, so a module first imported on
another thread would bind its tasks to Celery's default app and broker.
"""

from .celery_app import celery_app

__all__ = ["celery_app"]
