"""Regression tests for the Magic Chords API adapter."""

import json

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from scoreproof import magic_chords


def test_upload_uses_real_multipart_crlf(monkeypatch):
    captured = {}

    async def fake_run_in_threadpool(fn, *args):
        captured["args"] = args
        return 202, {}, b'{"job_id":"test-job","status":"processing"}'

    monkeypatch.setattr(magic_chords, "run_in_threadpool", fake_run_in_threadpool)
    app = Starlette(\n        routes=[Route("/analyze", magic_chords.analyze_upload, methods=["POST"])]\n    )
    audio = b"RIFF-test-audio"
    with TestClient(app) as client:
        response = client.post("/analyze?name=voice.wav", content=audio)

    assert response.status_code == 202
    assert response.json()["job_id"] == "test-job"
    body = captured["args"][2]
    boundary = captured["args"][3].split("boundary=", 1)[1].encode()
    assert body.startswith(b"--" + boundary + b"\r\n")
    assert b'Content-Disposition: form-data; name="file"; filename="voice.wav"\r\n' in body
    assert b"\r\n\r\n" in body
    assert body.endswith(b"\r\n--" + boundary + b"--\r\n")
    assert b"\\r\\n" not in body


def test_upload_rejects_empty_audio():
    app = Starlette(routes=[Route("/analyze", magic_chords.analyze_upload, methods=["POST"])])
    with TestClient(app) as client:
        response = client.post("/analyze?name=voice.wav", content=b"")
    assert response.status_code == 400
    assert "Choose an audio file" in response.json()["error"]


def test_url_analysis_requires_https():
    app = Starlette(\n        routes=[Route("/analyze-url", magic_chords.analyze_url, methods=["POST"])]\n    )
    with TestClient(app) as client:
        response = client.post("/analyze-url", json={"url": "http://example.com/song.mp3"})
    assert response.status_code == 400
    assert "HTTPS" in response.json()["error"]


def test_job_id_rejects_path_injection():
    from starlette.requests import Request

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/jobs/bad",
            "headers": [],
            "query_string": b"",
            "path_params": {"job_id": "../account"},
            "server": ("test", 80),
            "client": ("127.0.0.1", 1234),
            "scheme": "http",
            "http_version": "1.1",
        }
    )
    try:
        magic_chords._job_id(request)
    except magic_chords.MagicChordsError as exc:
        assert exc.status == 400
    else:
        raise AssertionError("Unsafe job ID was accepted")
