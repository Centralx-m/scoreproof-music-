"""Server-side Magic Chords API proxy for Scoreproof.

The commercial API key is read only from MAGIC_CHORDS_API_KEY and is never
sent to the browser. Job IDs are capability tokens supplied by Magic Chords.
"""
import json
import os
import secrets
import urllib.error
import urllib.parse
import urllib.request

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

API = "https://magic-chords.dev/api/v1/"
MAX_UPLOAD = 50 * 1024 * 1024


class MagicChordsError(Exception):
    def __init__(self, message: str, status: int = 502, retry_after: str | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def _request(path: str, method: str = "GET", data: bytes | None = None,
             content_type: str | None = None):
    headers = {"Accept": "application/json"}
    key = os.environ.get("MAGIC_CHORDS_API_KEY", "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(API + path.lstrip("/"), data=data,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=90) as response:
            body = response.read()
            return response.status, response.headers, body
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            payload = json.loads(body.decode("utf-8"))
            detail = payload.get("detail") or payload.get("error") or payload.get("message")
            if isinstance(detail, dict):
                detail = detail.get("message") or detail.get("error_key")
            message = str(detail or payload.get("error_key") or f"Magic Chords returned {exc.code}")
        except (ValueError, AttributeError):
            message = f"Magic Chords returned HTTP {exc.code}"
        raise MagicChordsError(message, exc.code, exc.headers.get("Retry-After")) from None
    except (urllib.error.URLError, TimeoutError) as exc:
        raise MagicChordsError(f"Magic Chords is temporarily unreachable: {exc}", 502) from None


def _error(exc: MagicChordsError):
    headers = {"Retry-After": exc.retry_after} if exc.retry_after else None
    return JSONResponse({"error": str(exc)}, status_code=exc.status, headers=headers)


async def analyze_upload(request: Request):
    name = request.query_params.get("name", "recording.wav")
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    if not name or len(name) > 180 or any(ord(c) < 32 for c in name):
        return JSONResponse({"error": "Invalid audio filename"}, status_code=400)
    data = await request.body()
    if not data:
        return JSONResponse({"error": "Choose an audio file first"}, status_code=400)
    if len(data) > MAX_UPLOAD:
        return JSONResponse({"error": "Audio file exceeds the 50 MB Scoreproof upload limit"}, status_code=413)
    boundary = "----ScoreproofMagic" + secrets.token_hex(16)
    safe_name = name.replace('"', "").replace("\r", "").replace("\n", "")
    body = (
        f"--{boundary}\\r\\n"
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\\r\\n'
        f"Content-Type: application/octet-stream\\r\\n\\r\\n"
    ).encode("utf-8") + data + f"\\r\\n--{boundary}--\\r\\n".encode("ascii")
    try:
        _, _, result = await run_in_threadpool(
            _request, "analyze", "POST", body, f"multipart/form-data; boundary={boundary}"
        )
        return JSONResponse(json.loads(result.decode("utf-8")), status_code=202)
    except MagicChordsError as exc:
        return _error(exc)
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"error": "Magic Chords returned an unreadable response"}, status_code=502)


async def analyze_url(request: Request):
    try:
        payload = await request.json()
        url = str(payload.get("url", "")).strip()
    except (ValueError, AttributeError):
        return JSONResponse({"error": "Send JSON with a public audio URL"}, status_code=400)
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return JSONResponse({"error": "Use a direct HTTPS audio URL"}, status_code=400)
    data = json.dumps({"url": url}).encode("utf-8")
    try:
        _, _, result = await run_in_threadpool(_request, "analyze/url", "POST", data, "application/json")
        return JSONResponse(json.loads(result.decode("utf-8")), status_code=202)
    except MagicChordsError as exc:
        return _error(exc)
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"error": "Magic Chords returned an unreadable response"}, status_code=502)


def _job_id(request: Request):
    job_id = request.path_params.get("job_id", "")
    if not job_id or len(job_id) > 200 or not all(c.isalnum() or c in "-_." for c in job_id):
        raise MagicChordsError("Invalid analysis job ID", 400)
    return job_id


async def job_status(request: Request):
    try:
        job_id = _job_id(request)
        _, _, result = await run_in_threadpool(_request, f"jobs/{job_id}")
        return JSONResponse(json.loads(result.decode("utf-8")))
    except MagicChordsError as exc:
        return _error(exc)
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"error": "Magic Chords returned an unreadable response"}, status_code=502)


async def job_result(request: Request):
    try:
        job_id = _job_id(request)
        _, _, result = await run_in_threadpool(_request, f"jobs/{job_id}/result")
        return JSONResponse(json.loads(result.decode("utf-8")))
    except MagicChordsError as exc:
        return _error(exc)
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"error": "Magic Chords returned an unreadable response"}, status_code=502)


async def job_export(request: Request):
    try:
        job_id = _job_id(request)
        fmt = request.query_params.get("format", "midi").lower()
        if fmt not in {"pdf", "midi", "musicxml", "txt", "csv", "json"}:
            return JSONResponse({"error": "Unsupported export format"}, status_code=400)
        _, headers, result = await run_in_threadpool(_request, f"jobs/{job_id}/export?format={fmt}")
        media = headers.get("Content-Type", "application/octet-stream")
        return Response(result, media_type=media, headers={
            "Content-Disposition": f'attachment; filename="scoreproof-analysis.{fmt}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        })
    except MagicChordsError as exc:
        return _error(exc)
