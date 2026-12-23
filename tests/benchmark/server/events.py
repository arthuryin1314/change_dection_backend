"""Isolated ASGI event export using the baseline request header."""

from contextvars import ContextVar
import json
import re
from threading import Lock
from time import perf_counter_ns, time_ns

from starlette.responses import JSONResponse

from tests.benchmark.measurements import REQUEST_HEADER


_key = re.compile(r'([0-9a-f]{32})/(u\d{3})/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)')
request_context: ContextVar[dict | None] = ContextVar('a1_server_event_context', default=None)


class ServerEvents:
    def __init__(self, run_id, stream, *, detailed=True):
        self.run_id = run_id
        self.stream = stream
        self.detailed = detailed
        self.lock = Lock()

    def write(self, event, **fields):
        with self.lock:
            record = {
                'runId': self.run_id,
                'event': event,
                'serverEpochMs': time_ns() / 1_000_000,
                'serverMonotonicNs': perf_counter_ns(),
                **fields,
            }
            self.stream.write(json.dumps(record, ensure_ascii=False) + '\n')
            self.stream.flush()

    def emit(self, event, **fields):
        context = request_context.get()
        if context is not None:
            self.write(event, **(context | fields))

    def wrap(self, app):
        async def measured_app(scope, receive, send):
            if scope['type'] != 'http':
                await app(scope, receive, send)
                return
            if scope['method'] == 'GET' and scope['path'] == '/api/__a1/clock':
                received = time_ns() / 1_000_000
                response = JSONResponse({
                    'runId': self.run_id,
                    'detailedTiming': self.detailed,
                    'serverReceivedEpochMs': received,
                    'serverSentEpochMs': time_ns() / 1_000_000,
                    'serverMonotonicNs': perf_counter_ns(),
                }, headers={'Cache-Control': 'no-store'})
                await response(scope, receive, send)
                return
            if not self.detailed:
                await app(scope, receive, send)
                return
            request_id = dict(scope['headers']).get(REQUEST_HEADER.encode('ascii'), b'').decode('latin-1')
            match = _key.fullmatch(request_id) if len(request_id) <= 180 else None
            if match is None or match.group(1) != self.run_id:
                await app(scope, receive, send)
                return
            _, account, business, attempt, sequence = match.groups()
            context = {'requestId': request_id, 'account': account, 'business': business,
                       'attempt': attempt, 'sequence': sequence, 'kind': 'http',
                       'method': scope['method'], 'path': scope['path']}
            token = request_context.set(context)
            status = None
            body_bytes = 0

            async def measured_send(message):
                nonlocal status, body_bytes
                await send(message)
                if message['type'] == 'http.response.start':
                    status = message['status']
                    self.emit('response_started', httpStatus=status)
                elif message['type'] == 'http.response.body':
                    body_bytes += len(message.get('body', b''))
                    if not message.get('more_body', False):
                        self.emit('response_sent', httpStatus=status, bytes=body_bytes)

            try:
                self.emit('request_received')
                await app(scope, receive, measured_send)
            except BaseException as error:
                self.emit('request_interrupted', errorType=type(error).__name__, httpStatus=status)
                raise
            finally:
                request_context.reset(token)

        return measured_app
