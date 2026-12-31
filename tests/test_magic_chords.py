"""Tests for the Magic Chords server-side API proxy."""

import json
import urllib.error

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from scoreproof import magic_chords as mc


@pytest.fixture
def client():
    app = Starlette(routes=[
        Route("/analyze", mc.analyze_upload, methods=["POST"]),
        Route("/url", mc.analyze_url, methods=["POST"]),
        Route("/jobs/{job_id}", mc.job_status),
        Route("/jobs/{job_id}/result", mc.job_result),
        Route("/jobs/{job_id}/export", mc.job_export),
    ])
    return TestClient(app)


class Headers(dict):
    pass


def fake_request(monkeypatch, result=None, error=None, seen=None):
    def call(path, method="GET", data=None, content_type=None):
        if seen is not None:
            seen.update(path=path, method=method, data=data, content_type=content_type)
        if error:
            raise error
        payload = result if result is not None else {"ok": True}
        return 200, Headers({"Content-Type": "application/json"}), json.dumps(payload).encode()
    monkeypatch.setattr(mc, "_request", call)


def test_upload_validation_and_multipart(client, monkeypatch):
    assert client.post("/analyze?name=").status_code == 400
    assert client.post("/analyze", content=b"").status_code == 400
    monkeypatch.setattr(mc, "MAX_UPLOAD", 2)
    assert client.post("/analyze", content=b"123").status_code == 413
    monkeypatch.setattr(mc, "MAX_UPLOAD", 50)
    seen = {}
    fake_request(monkeypatch, {"job_id": "abc123"}, seen=seen)
    response = client.post("/analyze?name=../demo.wav", content=b"audio")
    assert response.status_code == 202
    assert response.json()["job_id"] == "abc123"
    assert seen["path"] == "analyze" and seen["method"] == "POST"
    assert b'filename="demo.wav"' in seen["data"]
    assert b"audio" in seen["data"]
    assert b"\\r\\n" not in seen["data"]
    assert "multipart/form-data; boundary=" in seen["content_type"]


def test_upload_provider_and_json_errors(client, monkeypatch):
    fake_request(monkeypatch, error=mc.MagicChordsError("quota full", 402))
    response = client.post("/analyze?name=take.wav", content=b"audio")
    assert response.status_code == 402
    monkeypatch.setattr(mc, "_request", lambda *a, **k: (200, {}, b"not json"))
    assert client.post("/analyze?name=take.wav", content=b"audio").status_code == 502


def test_url_validation_and_success(client, monkeypatch):
    assert client.post("/url", content=b"{").status_code == 400
    assert client.post("/url", json={"url": "http://example.com/a.mp3"}).status_code == 400
    seen = {}
    fake_request(monkeypatch, {"job_id": "url123"}, seen=seen)
    response = client.post("/url", json={"url": "https://cdn.example/song.mp3"})
    assert response.status_code == 202
    assert seen["path"] == "analyze/url"
    assert json.loads(seen["data"])["url"] == "https://cdn.example/song.mp3"


def test_url_provider_and_json_errors(client, monkeypatch):
    fake_request(monkeypatch, error=mc.MagicChordsError("not permitted", 400))
    assert client.post("/url", json={"url": "https://example.com/a.mp3"}).status_code == 400
    monkeypatch.setattr(mc, "_request", lambda *a, **k: (200, {}, b"!"))
    assert client.post("/url", json={"url": "https://example.com/a.mp3"}).status_code == 502


def test_status_result_and_invalid_job_id(client, monkeypatch):
    fake_request(monkeypatch, {"status": "processing"})
    assert client.get("/jobs/job-123").json()["status"] == "processing"
    assert client.get("/jobs/job-123/result").status_code == 200
    assert client.get("/jobs/bad%2Fid").status_code == 400
    fake_request(monkeypatch, error=mc.MagicChordsError("unknown job", 404))
    assert client.get("/jobs/job-123").status_code == 404
    assert client.get("/jobs/job-123/result").status_code == 404


def test_status_result_bad_json(client, monkeypatch):
    monkeypatch.setattr(mc, "_request", lambda *a, **k: (200, {}, b"!"))
    assert client.get("/jobs/job-123").status_code == 502
    assert client.get("/jobs/job-123/result").status_code == 502


def test_export_formats_headers_and_errors(client, monkeypatch):
    assert client.get("/jobs/job-123/export?format=exe").status_code == 400
    monkeypatch.setattr(
        mc, "_request",
        lambda *a, **k: (200, Headers({"Content-Type": "audio/midi"}), b"MThd"),
    )
    response = client.get("/jobs/job-123/export?format=midi")
    assert response.status_code == 200 and response.content == b"MThd"
    assert response.headers["content-disposition"].endswith('scoreproof-analysis.midi"')
    assert response.headers["cache-control"] == "no-store"
    fake_request(monkeypatch, error=mc.MagicChordsError("not ready", 409))
    assert client.get("/jobs/job-123/export?format=midi").status_code == 409


def test_request_auth_and_error_translation(monkeypatch):
    class Response:
        status = 200
        headers = Headers({"Content-Type": "application/json"})

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"ok":true}'

    captured = {}

    def urlopen(request, timeout):
        captured["headers"] = dict(request.header_items())
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setenv("MAGIC_CHORDS_API_KEY", "mc_test_secret")
    monkeypatch.setattr(mc.urllib.request, "urlopen", urlopen)
    assert mc._request("limits")[2] == b'{"ok":true}'
    assert captured["headers"]["Authorization"] == "Bearer mc_test_secret"
    assert captured["timeout"] == 90

    class ErrorHeaders(dict):
        pass

    fp = type("Body", (), {"read": lambda self: b'{"detail":"try later"}'})()
    http_error = urllib.error.HTTPError(
        "https://magic-chords.dev/api/v1/jobs", 429, "Too Many",
        ErrorHeaders({"Retry-After": "20"}), fp
    )
    monkeypatch.setattr(
        mc.urllib.request, "urlopen",
        lambda *a, **k: (_ for _ in ()).throw(http_error),
    )
    with pytest.raises(mc.MagicChordsError, match="try later") as caught:
        mc._request("jobs/x")
    assert caught.value.status == 429 and caught.value.retry_after == "20"

    monkeypatch.setattr(
        mc.urllib.request, "urlopen",
        lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError("offline")),
    )
    with pytest.raises(mc.MagicChordsError, match="temporarily unreachable"):
        mc._request("jobs/x")


def test_error_response_includes_retry_after():
    response = mc._error(mc.MagicChordsError("slow down", 429, "12"))
    assert response.status_code == 429
    assert response.headers["retry-after"] == "12"
