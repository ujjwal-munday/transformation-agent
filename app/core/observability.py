"""Structured, payload-free operational logging to stderr."""
import contextvars
import functools
import inspect
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from uuid import uuid4

correlation_id = contextvars.ContextVar('correlation_id', default='')
logger = logging.getLogger('transformation_agent')


class JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({'timestamp': datetime.now(timezone.utc).isoformat(),
            'level': record.levelname, 'event': record.getMessage(),
            'correlation_id': correlation_id.get() or os.getenv('TRANSFORMATION_TRACE_ID', ''),
            **getattr(record, 'safe_fields', {})}, ensure_ascii=True)


def configure_logging():
    level = os.getenv('LOG_LEVEL', 'INFO').upper()
    if level not in ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'):
        raise ValueError('LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL.')
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


def event(name, level=logging.INFO, **fields):
    # Never accept payloads, arbitrary objects, exception messages or credentials.
    allowed = {'operation', 'duration_ms', 'status_code', 'method', 'route', 'exception_type',
               'frames', 'job_id', 'passed', 'stage', 'steps', 'outcome', 'error_code',
               'client_request_id', 'channel', 'service_id', 'error_count'}
    logger.log(level, name, extra={'safe_fields': {k: v for k, v in fields.items() if k in allowed}})


def exception_event(operation, exc=None, handled=False):
    exc = exc if exc is not None else sys.exception()
    frames = []
    tb = getattr(exc, '__traceback__', None)
    while tb is not None:
        # File name/line/function only; never source lines, locals or exception text.
        frames.append({'file': os.path.basename(tb.tb_frame.f_code.co_filename),
                       'line': tb.tb_lineno, 'function': tb.tb_frame.f_code.co_name})
        tb = tb.tb_next
    event('exception.handled' if handled else 'operation.failed',
          logging.WARNING if handled else logging.ERROR, operation=operation,
          exception_type=type(exc).__name__, frames=frames[-8:])


def traced(operation, level=logging.DEBUG):
    """Preserve signatures and behavior; never log arguments or returned objects."""
    def decorate(function):
        signature = inspect.signature(function)
        has_job_id = 'job_id' in signature.parameters
        def start():
            configure_logging()
            event('operation.started', level, operation=operation)
            return time.monotonic()

        def finish(started, result):
            fields = {'operation': operation, 'duration_ms': round((time.monotonic()-started)*1000, 2)}
            if isinstance(result, dict):
                data = result.get('data', result)
                if isinstance(data, dict) and type(data.get('passed')) is bool:
                    fields['passed'] = data['passed']
                if isinstance(data, dict) and data.get('status') in ('queued', 'running', 'completed', 'failed', 'disabled', 'preparation_blocked', 'waiting_for_benchmark'):
                    fields['outcome'] = data['status']
            event('operation.completed', level, **fields)

        if inspect.iscoroutinefunction(function):
            @functools.wraps(function)
            async def asynchronous(*args, **kwargs):
                started = start()
                try:
                    result = await function(*args, **kwargs)
                    finish(started, result)
                    return result
                except Exception as exc:
                    exception_event(operation, exc)
                    raise
            return asynchronous

        @functools.wraps(function)
        def synchronous(*args, **kwargs):
            started = start()
            token = None
            try:
                if has_job_id:
                    bound = signature.bind_partial(*args, **kwargs)
                    job_id = bound.arguments.get('job_id')
                    if type(job_id) is int:
                        token = correlation_id.set('job-' + str(job_id))
                        event('job.step', level, operation=operation, job_id=job_id)
                result = function(*args, **kwargs)
                finish(started, result)
                return result
            except Exception as exc:
                exception_event(operation, exc)
                raise
            finally:
                if token is not None: correlation_id.reset(token)
        return synchronous
    return decorate


_CONTEXT_PATH = '/transformation-agent'
_ERROR_CODES = {400: 'BAD_REQUEST', 401: 'UNAUTHORIZED', 403: 'FORBIDDEN', 404: 'NOT_FOUND',
                405: 'METHOD_NOT_ALLOWED', 409: 'CONFLICT', 422: 'VALIDATION_ERROR', 429: 'RATE_LIMITED',
                500: 'INTERNAL_ERROR', 503: 'SERVICE_UNAVAILABLE', 504: 'TIMEOUT'}
_ROUTES = frozenset({
    '/health', '/ready', '/api/v2/health', '/api/v2/docs', '/api/v2/openapi.json',
    '/api/v2/transformations/mapping-fields', '/api/v2/transformations/generate',
    '/api/v2/transformations/test', '/api/v2/transformations/tools',
    '/api/v2/transformations/feedback', '/api/v2/transformations/model',
    '/api/v2/transformations/model/generate', '/api/v2/transformations/documents',
    '/api/v2/transformations/presets', '/api/v2/transformations/onboard',
})


def request_route(path):
    """Return a known route template. Unknown paths stay unnamed so a secret in the URL is not logged."""
    path = (path or '').split('?', 1)[0]
    if path.startswith(_CONTEXT_PATH):
        path = path[len(_CONTEXT_PATH):] or '/'
    if len(path) > 1:
        path = path.rstrip('/')
    if path in _ROUTES:
        return path
    # A mounted router sees the path after /api/v2. Log the public route, not that suffix.
    mounted = '/api/v2' + path if path.startswith('/') else path
    return mounted if mounted in _ROUTES else 'unmatched'


def _header(scope, name):
    target = name.lower().encode()
    for key, value in scope.get('headers') or []:
        if key.lower() == target:
            try:
                return value.decode('ascii')
            except UnicodeError:
                return ''
    return ''


def _safe_token(value, limit=80):
    if value and len(value) <= limit and all(character.isalnum() or character in '._-' for character in value):
        return value
    return ''


class RequestLoggingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        token = correlation_id.set(uuid4().hex)
        started, status = time.monotonic(), 500
        route = request_route(scope.get('path'))
        trace = {'method': scope['method'], 'route': route}
        client_request_id = _safe_token(_header(scope, 'x-request-id'))
        channel = _safe_token(_header(scope, 'x-channel-name'))
        service_id = _safe_token(_header(scope, 'x-service-id'))
        if client_request_id:
            trace['client_request_id'] = client_request_id
        if channel:
            trace['channel'] = channel
        if service_id:
            trace['service_id'] = service_id
        event('request.started', **trace)

        async def wrapped_send(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
                message = {**message, 'headers': [(k, v) for k, v in message.get('headers', []) if k.lower() != b'x-request-id'] +
                           [(b'x-request-id', correlation_id.get().encode('ascii'))]}
            await send(message)
        try:
            await self.app(scope, receive, wrapped_send)
        except Exception as exc:
            exception_event('http.request', exc)
            raise
        finally:
            completed = {**trace, 'status_code': status, 'duration_ms': round((time.monotonic()-started)*1000, 2)}
            if status >= 400:
                completed['error_code'] = _ERROR_CODES.get(status, 'INTERNAL_ERROR')
            event('request.completed', logging.ERROR if status >= 500 else logging.WARNING if status >= 400 else logging.INFO,
                  **completed)
            correlation_id.reset(token)


def child_environment():
    return {**os.environ, 'TRANSFORMATION_TRACE_ID': correlation_id.get() or os.getenv('TRANSFORMATION_TRACE_ID', '')}
