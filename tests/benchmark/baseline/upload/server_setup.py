"""Isolated upload receipts and a one-file HTTP transfer control for A2."""

from contextlib import contextmanager
import os
import re
from unittest.mock import patch

from starlette.responses import JSONResponse

from tests.benchmark.server.events import request_context


CHUNK_PATH = re.compile(r'/api/images/uploads/[a-f0-9]{32}/chunks/\d+')
DIRECT_PATH = '/api/__a2/direct'


def configure_geoserver(port, run_id):
    user = os.environ.get('A2_GEOSERVER_USER')
    password = os.environ.get('A2_GEOSERVER_PASSWORD')
    if not user or not password:
        raise ValueError('Set the isolated A2_GEOSERVER_USER and A2_GEOSERVER_PASSWORD')
    url = f'http://127.0.0.1:{port}/geoserver'
    os.environ.update(GEOSERVER_URL=url, GEOSERVER_USER=user, GEOSERVER_PASSWORD=password,
                      GEOSERVER_WORKSPACE=f'a2_{run_id}', NO_PROXY='127.0.0.1,localhost')
    return url


def observe_uploads(app, scratch, events, *, expected_bytes):
    destination = scratch / 'uploads' / 'a2-direct.tif'

    async def direct(scope, receive, send):
        context = request_context.get()
        length = dict(scope['headers']).get(b'content-length')
        if scope['method'] != 'POST' or context is None or context['business'] != 'direct':
            response = JSONResponse({'detail': 'Unknown A2 route'}, status_code=404)
        elif length != str(expected_bytes).encode('ascii'):
            response = JSONResponse({'detail': 'A2 file size mismatch'}, status_code=422)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                stream = destination.open('xb')
            except FileExistsError:
                response = JSONResponse({'detail': 'A2 direct transfer already recorded'}, status_code=409)
            else:
                written = 0
                complete = False
                try:
                    received_all = False
                    with stream:
                        while True:
                            message = await receive()
                            if message['type'] == 'http.disconnect':
                                return
                            data = message.get('body', b'')
                            if written + len(data) > expected_bytes:
                                break
                            written += stream.write(data)
                            if not message.get('more_body', False):
                                received_all = written == expected_bytes
                                break
                    complete = received_all
                finally:
                    if not complete:
                        destination.unlink(missing_ok=True)
                if complete:
                    events.emit('direct_file_received', bytes=written)
                    response = JSONResponse({'bytes': written})
                else:
                    response = JSONResponse({'detail': 'A2 file size mismatch'}, status_code=422)
        await response(scope, receive, send)

    async def measured_app(scope, receive, send):
        if scope['type'] != 'http':
            return await app(scope, receive, send)
        path = scope['path']
        if path == DIRECT_PATH:
            return await direct(scope, receive, send)
        if not ((scope['method'] == 'POST' and path == '/api/images') or
                (scope['method'] == 'PUT' and CHUNK_PATH.fullmatch(path))):
            return await app(scope, receive, send)
        body_bytes = 0

        async def measured_receive():
            nonlocal body_bytes
            message = await receive()
            if message['type'] == 'http.request':
                body_bytes += len(message.get('body', b''))
                if not message.get('more_body', False):
                    events.emit('upload_body_received', bytes=body_bytes)
            return message

        return await app(scope, measured_receive, send)

    return measured_app


@contextmanager
def observe_upload_storage(events):
    from services.image import lifecycle, map_publications

    merge_tif = lifecycle._merge_tif
    publish = map_publications.publish_geotiff_layer

    def merge(meta, chunk_paths, *args):
        events.emit('image_merge_started', chunkCount=len(chunk_paths))
        path, bbox, content = merge_tif(meta, chunk_paths, *args)
        events.emit('image_merge_finished', sha256=content.sha256, bytes=content.raster_identity.size)
        return path, bbox, content

    async def publish_layer(path, layer):
        events.emit('map_publish_started')
        try:
            result = await publish(path, layer)
        except Exception as error:
            events.emit('map_publish_failed', errorType=type(error).__name__)
            raise
        events.emit('map_publish_finished')
        return result

    with patch.object(lifecycle, '_merge_tif', merge), patch.object(map_publications, 'publish_geotiff_layer', publish_layer):
        yield
