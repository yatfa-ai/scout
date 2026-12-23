"""Registered tasks. Only the smoke-test task exists so far: no email task."""

from .app import app


@app.task(name='scout.ping')
def ping():
    """Proves the queue, the worker and the tables work end to end."""
    return 'pong'
