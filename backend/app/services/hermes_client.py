"""Client for the local Hermes gateway API.

The assistant talks to Hermes through this thin wrapper: sessions, background
runs and their event stream. The API key is read at runtime (environment
first, then the Hermes .env) and is never stored in the workbench database.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, AsyncIterator

import httpx

from .. import config

DEFAULT_BASE_URL = "http://127.0.0.1:8642"
VIRTUAL_MODEL = "hermes-agent"
ACTIVE_STATUSES = frozenset({
    "started", "queued", "in_progress", "running", "pending",
    # A run parked on the user is still running.
    "waiting_for_approval", "waiting_for_clarify", "stopping",
})
TERMINAL_EVENTS = ("run.completed", "run.failed", "run.cancelled", "run.incomplete")


class HermesError(RuntimeError):
    """A failed call to the gateway; ``status`` is 0 when it could not be reached."""

    def __init__(self, status: int, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def base_url() -> str:
    return os.environ.get("HERMES_API_URL", DEFAULT_BASE_URL).rstrip("/")


def api_key() -> str | None:
    value = os.environ.get("HERMES_API_KEY") or config.get_secret("API_SERVER_KEY")
    return value.strip() if value and value.strip() else None


def _headers() -> dict[str, str]:
    key = api_key()
    if not key:
        raise HermesError(0, "未找到 Hermes 的 API 密钥（API_SERVER_KEY）", "missing_key")
    return {"Authorization": f"Bearer {key}"}


def _error(response: httpx.Response) -> HermesError:
    message, code = response.text[:200], None
    try:
        body = response.json()
        detail = body.get("error", body) if isinstance(body, dict) else body
        if isinstance(detail, dict):
            message = str(detail.get("message") or message)
            code = detail.get("code") or detail.get("type")
    except ValueError:
        pass
    return HermesError(response.status_code, message, code)


_client: httpx.AsyncClient | None = None
_client_loop: Any = None


def _client_for_loop() -> httpx.AsyncClient:
    """One pooled client per event loop; building a client costs seconds on Windows."""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        if _client is not None and not _client.is_closed:
            _client.sync_close()
        _client = httpx.AsyncClient()
        _client_loop = loop
    return _client


async def aclose() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


async def request(
    method: str, path: str, body: Any = None, timeout: float = 30.0
) -> Any:
    headers = _headers()
    try:
        response = await _client_for_loop().request(
            method, base_url() + path, json=body, headers=headers, timeout=timeout
        )
    except httpx.HTTPError as exc:
        raise HermesError(
            0, f"无法连接 Hermes 网关（{exc.__class__.__name__}）", "unreachable"
        ) from exc
    if response.status_code >= 300:
        raise _error(response)
    if not response.text.strip():
        return None
    return json.loads(response.text)


async def health() -> dict[str, Any]:
    """Reachability check; /health needs no key."""
    try:
        response = await _client_for_loop().get(base_url() + "/health", timeout=5.0)
    except (httpx.HTTPError, ValueError):
        return {"reachable": False, "error": "网关未启动或无法连接"}
    if response.status_code != 200:
        return {"reachable": False, "error": f"网关返回 HTTP {response.status_code}"}
    try:
        return {"reachable": True, "version": (response.json() or {}).get("version")}
    except ValueError:
        return {"reachable": True, "version": None}


async def stream_events(
    run_id: str, idle_timeout: float = 180.0
) -> AsyncIterator[dict[str, Any]]:
    """Yield one dict per server-sent event of a run until Hermes closes the stream."""
    timeout = httpx.Timeout(connect=10.0, read=idle_timeout, write=10.0, pool=10.0)
    async with _client_for_loop().stream(
        "GET",
        f"{base_url()}/v1/runs/{run_id}/events",
        headers={**_headers(), "Accept": "text/event-stream"},
        timeout=timeout,
    ) as response:
        if response.status_code >= 300:
            await response.aread()
            raise _error(response)
        named_event, data_lines = "", []
        async for line in response.aiter_lines():
            if not line:
                if data_lines:
                    raw = "\n".join(data_lines)
                    data_lines = []
                    try:
                        payload = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(payload, dict):
                        if named_event and not payload.get("event"):
                            payload["event"] = named_event
                        yield payload
                named_event = ""
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line.startswith("event:"):
                named_event = line[6:].strip()


async def create_session(title: str) -> str:
    created = await request("POST", "/api/sessions", {"title": title})
    session = created.get("session", created) if isinstance(created, dict) else {}
    session_id = str((session or {}).get("id") or "")
    if not session_id:
        raise HermesError(502, "Hermes 未返回会话编号", "empty_session")
    return session_id


async def delete_session(session_id: str) -> None:
    await request("DELETE", f"/api/sessions/{session_id}")


async def rename_session(session_id: str, title: str) -> None:
    await request("PATCH", f"/api/sessions/{session_id}", {"title": title})


async def list_sessions(limit: int = 100) -> list[dict[str, Any]]:
    data = await request("GET", f"/api/sessions?limit={limit}")
    return list(data.get("data", [])) if isinstance(data, dict) else []


async def session_messages(
    session_id: str, tool_preview_chars: int = 800
) -> list[dict[str, Any]]:
    """Newest page of a transcript, oldest first."""
    data = await request(
        "GET",
        f"/api/sessions/{session_id}/messages?tool_preview_chars={tool_preview_chars}",
    )
    items = list(data.get("data", [])) if isinstance(data, dict) else []
    return sorted(
        items, key=lambda m: (float(m.get("timestamp") or 0), str(m.get("id")))
    )


async def create_run(
    session_id: str,
    text: str,
    images: tuple[str, ...] = (),
    instructions: str = "",
) -> dict[str, Any]:
    """Start a background run; Hermes keeps executing it after the caller disconnects."""
    if images:
        # Chat Completions spelling: with the Responses spelling the first model
        # call fails with a 422 and Hermes has to fall back to its vision tool.
        content: list[dict[str, Any]] = [{"type": "text", "text": text}]
        content += [{"type": "image_url", "image_url": {"url": url}} for url in images]
        user_input: Any = [{"role": "user", "content": content}]
    else:
        user_input = text
    body: dict[str, Any] = {
        "session_id": session_id,
        "input": user_input,
        "model": VIRTUAL_MODEL,
    }
    if instructions:
        body["instructions"] = instructions
    run = await request("POST", "/v1/runs", body, timeout=60.0)
    if not isinstance(run, dict) or not run.get("run_id"):
        raise HermesError(502, "Hermes 未返回任务编号", "empty_run")
    return run


async def run_status(run_id: str) -> dict[str, Any]:
    data = await request("GET", f"/v1/runs/{run_id}")
    return data if isinstance(data, dict) else {}


async def stop_run(run_id: str) -> dict[str, Any]:
    data = await request("POST", f"/v1/runs/{run_id}/stop")
    return data if isinstance(data, dict) else {}


async def respond_approval(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
    data = await request("POST", f"/v1/runs/{run_id}/approval", body)
    return data if isinstance(data, dict) else {}


async def respond_clarify(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """Answer a question the agent asked mid-run."""
    data = await request("POST", f"/v1/runs/{run_id}/clarify", body)
    return data if isinstance(data, dict) else {}
