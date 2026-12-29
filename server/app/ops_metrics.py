"""Pure ASGI HTTP metrics collector; never buffers streaming SSE responses."""
import asyncio
import logging
import threading
import time

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .db import SessionLocal

log = logging.getLogger("app.ops_metrics")

RETENTION_SECONDS = 14 * 86400
_PRUNE_INTERVAL_SECONDS = 3600.0
_MAX_PENDING_BUCKETS = 5000

_lock = threading.Lock()
_pending: dict[tuple[int, str, str, str], list[float]] = {}
_last_prune_at: float = 0.0


def _status_class(code: int) -> str:
    if 200 <= code < 300:
        return "2xx"
    if 300 <= code < 400:
        return "3xx"
    if 400 <= code < 500:
        return "4xx"
    return "5xx"


def reset_memory_metrics() -> None:
    """Clear in-memory pending counters (intended for test isolation)."""
    with _lock:
        _pending.clear()


def _record(method: str, route: str, status: int, latency_ms: float) -> None:
    minute_ts = (int(time.time()) // 60) * 60
    key = (minute_ts, method[:10], route[:120], _status_class(status))
    with _lock:
        bucket = _pending.get(key)
        if bucket is not None:
            bucket[0] += 1
            bucket[1] += latency_ms
            if latency_ms > bucket[2]:
                bucket[2] = latency_ms
        elif len(_pending) < _MAX_PENDING_BUCKETS:
            _pending[key] = [1.0, latency_ms, latency_ms]


def flush_http_metrics(db=None) -> int:
    """Atomically swap and persist pending minute buckets. Never raises to callers."""
    global _last_prune_at
    with _lock:
        if not _pending:
            return 0
        batch = dict(_pending)
        _pending.clear()

    own_session = db is None
    session = SessionLocal() if own_session else db
    try:
        dialect = session.get_bind().dialect.name
        max_fn = "GREATEST" if dialect == "postgresql" else "MAX"
        stmt = text(f"""
            INSERT INTO ops_http_minutes (minute_ts, method, route, status_class, count, latency_sum_ms, latency_max_ms)
            VALUES (:minute_ts, :method, :route, :status_class, :count, :latency_sum_ms, :latency_max_ms)
            ON CONFLICT (minute_ts, method, route, status_class) DO UPDATE SET
                count = ops_http_minutes.count + excluded.count,
                latency_sum_ms = ops_http_minutes.latency_sum_ms + excluded.latency_sum_ms,
                latency_max_ms = {max_fn}(ops_http_minutes.latency_max_ms, excluded.latency_max_ms)
        """)
        params = [
            {
                "minute_ts": k[0],
                "method": k[1],
                "route": k[2],
                "status_class": k[3],
                "count": int(v[0]),
                "latency_sum_ms": float(v[1]),
                "latency_max_ms": float(v[2]),
            }
            for k, v in batch.items()
        ]
        session.execute(stmt, params)

        now_mono = time.monotonic()
        if now_mono - _last_prune_at >= _PRUNE_INTERVAL_SECONDS:
            cutoff = int(time.time()) - RETENTION_SECONDS
            session.execute(text("DELETE FROM ops_http_minutes WHERE minute_ts < :cutoff"), {"cutoff": cutoff})
            _last_prune_at = now_mono

        if own_session:
            session.commit()
        else:
            session.flush()
        return len(params)
    except (SQLAlchemyError, OSError) as exc:
        if own_session:
            session.rollback()
        log.warning("ops_http_metrics_flush_failed error=%s", type(exc).__name__)
        # Merge unsaved counts back into memory without exceeding the cap.
        with _lock:
            for k, v in batch.items():
                cur = _pending.get(k)
                if cur is not None:
                    cur[0] += v[0]
                    cur[1] += v[1]
                    if v[2] > cur[2]:
                        cur[2] = v[2]
                elif len(_pending) < _MAX_PENDING_BUCKETS:
                    _pending[k] = v
        return 0
    finally:
        if own_session:
            session.close()


async def flush_forever(interval_seconds: float = 30.0) -> None:
    try:
        while True:
            await asyncio.sleep(interval_seconds)
            await asyncio.to_thread(flush_http_metrics)
    except asyncio.CancelledError:
        await asyncio.to_thread(flush_http_metrics)
        raise


class OpsHttpMetricsMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        raw_path = scope.get("path", "")
        if raw_path.startswith("/ops/"):
            return await self.app(scope, receive, send)

        method = str(scope.get("method", "GET")).upper()
        status = 500
        start = time.monotonic()

        async def capture_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, capture_send)
        finally:
            elapsed_ms = max(0.0, (time.monotonic() - start) * 1000.0)
            route_obj = scope.get("route")
            route_path = getattr(route_obj, "path", None)
            if not isinstance(route_path, str) or not route_path:
                route_path = "UNMATCHED"
            _record(method, route_path, status, elapsed_ms)
