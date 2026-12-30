"""Keep the Windows Gradio upload reply behind its background file move."""

import asyncio

import pytest
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse

from desktop_webui import WaitForGradioUpload


def test_upload_waits_for_replacement_before_revealing_the_path(tmp_path):
    cached = tmp_path / "reference.wav"
    cached.write_bytes(b"old")
    replies = []

    async def move():
        cached.write_bytes(b"")
        await asyncio.sleep(0)
        cached.write_bytes(b"complete")

    async def app(scope, receive, send):
        response = JSONResponse([str(cached)], background=BackgroundTask(move))
        await response(scope, receive, send)

    async def send(message):
        assert cached.read_bytes() == b"complete"
        replies.append(message["type"])

    scope = {"type": "http", "method": "POST", "path": "/gradio_api/upload"}
    asyncio.run(WaitForGradioUpload(app)(scope, None, send))
    assert replies == ["http.response.start", "http.response.body"]


def test_failed_move_never_returns_a_successful_path():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b'["reference.wav"]'})
        raise OSError("cache move failed")

    async def send(message):
        pytest.fail(f"Unexpected success response: {message}")

    scope = {"type": "http", "method": "POST", "path": "/gradio_api/upload"}
    with pytest.raises(OSError, match="cache move failed"):
        asyncio.run(WaitForGradioUpload(app)(scope, None, send))


@pytest.mark.parametrize("scope", [
    {"type": "http", "path": "/gradio_api/file=reference.wav", "method": "GET"},
    {"type": "http", "path": "/v1/audio/speech", "method": "POST"},
    {"type": "http", "path": "/gradio_api/upload_progress", "method": "GET"},
    {"type": "websocket"},
    {"type": "lifespan"},
])
def test_other_requests_stream_directly(scope):
    async def original_send(message):
        pass

    async def app(scope, receive, send):
        assert send is original_send

    asyncio.run(WaitForGradioUpload(app)(scope, None, original_send))
