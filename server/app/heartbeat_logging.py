"""Log all heartbeat outcomes, including auth, validation and rate-limit failures."""
import json
import logging
import time
from uuid import UUID, uuid4
from .services.heartbeats import log


class AccessLogPrivacyFilter(logging.Filter):
    def filter(self, record):
        # Uvicorn's request target may contain search text or temporary media query tokens.
        if isinstance(record.args, tuple) and len(record.args) == 5 and isinstance(record.args[2], str):
            args = list(record.args)
            args[2] = args[2].split("?", 1)[0]
            record.args = tuple(args)
        return True


class HeartbeatLoggingMiddleware:
    def __init__(self, app):
        self.app = app
        access = logging.getLogger("uvicorn.access")
        if not any(isinstance(f, AccessLogPrivacyFilter) for f in access.filters):
            access.addFilter(AccessLogPrivacyFilter())

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['path'] not in ('/chat/heartbeat', '/chat/heartbeat/reports', '/chat/heartbeat/diagnostics'):
            return await self.app(scope, receive, send)
        headers = dict(scope.get('headers', []))
        try:
            request_id = str(UUID(headers.get(b'x-trace-id', b'').decode('ascii')))
        except (ValueError, UnicodeError):
            request_id = str(uuid4())
        context = {'event': 'heartbeat_http', 'request_id': request_id,
                   'operation': 'diagnostics' if scope['path'].endswith('/diagnostics') else 'report'}
        scope.setdefault('state', {})['heartbeat_log'] = context
        status, start = 500, time.monotonic()
        async def logged_send(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
                message = {**message, 'headers': [*message.get('headers', []), (b'x-request-id', request_id.encode())]}
            await send(message)
        try:
            await self.app(scope, receive, logged_send)
        finally:
            log.info(json.dumps({**context, 'status': status,
                'duration_ms': round((time.monotonic() - start) * 1000, 1)}, ensure_ascii=False))
