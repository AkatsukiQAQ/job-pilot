"""Shared FastAPI plumbing: the per-request connection, settings access, coded errors.

Extracted so the three routers (api, sources, review) can share it without importing each
other.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request

from jobpilot.settings import Settings
from jobpilot.store.db import connect


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    """One connection per request, usable off its creating thread.

    FastAPI runs a sync generator dependency's setup code, the endpoint body, and the teardown
    code as separate submissions to its threadpool, so the connection can be opened on one
    worker thread and closed on another; ``check_same_thread=False`` allows that. Each request
    still gets its own connection.
    """
    conn = connect(request.app.state.settings.db_path, check_same_thread=False)
    try:
        yield conn
    finally:
        conn.close()


Conn = Annotated[sqlite3.Connection, Depends(get_conn)]


def error(status_code: int, code: str, **extra: Any) -> HTTPException:
    """An HTTPException whose detail is a code the frontend can translate."""
    return HTTPException(status_code, {"code": code, **extra})


def settings_of(request: Request) -> Settings:
    settings = request.app.state.settings
    assert isinstance(settings, Settings)
    return settings


__all__ = ["Conn", "error", "get_conn", "settings_of"]
