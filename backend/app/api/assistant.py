"""Assistant endpoints: conversations executed by the local Hermes agent."""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import AssistantSession, Task
from ..services import assistant_service as service
from ..services import hermes_client
from ..services.hermes_client import HermesError

router = APIRouter(prefix="/assistant", tags=["assistant"])

MAX_IMAGES = 6
MAX_IMAGE_CHARS = 8_000_000
APPROVAL_CHOICES = {"once", "session", "always", "deny"}
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "tauri.localhost"}


def local_only(request: Request) -> None:
    """These endpoints can make the agent run commands, so only pages served
    from this machine (browser tab or desktop dock) may call them."""
    origin = request.headers.get("origin")
    if not origin:
        return
    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https", "tauri"} or (parsed.hostname or "") not in _LOCAL_HOSTS:
        raise HTTPException(status_code=403, detail="请求来源不被允许")


class SessionCreate(BaseModel):
    task_id: int | None = None
    title: str | None = Field(default=None, max_length=300)
    as_task: bool = False
    category: str | None = Field(default=None, max_length=40)


class RunCreate(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    images: list[str] = Field(default_factory=list, max_length=MAX_IMAGES)


class ApprovalChoice(BaseModel):
    choice: str
    request_id: str | None = None


class ClarifyAnswer(BaseModel):
    answer: str = Field(min_length=1, max_length=2000)
    request_id: str | None = None


async def _call(awaitable: Any) -> Any:
    """Translate gateway failures into HTTP errors the page can show."""
    try:
        return await awaitable
    except HermesError as exc:
        if exc.status == 0:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if exc.status == 404:
            raise HTTPException(status_code=404, detail="Hermes 中找不到这条记录") from exc
        if exc.status in (400, 409):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raise HTTPException(status_code=502, detail=f"Hermes 返回错误：{exc}") from exc


def _binding(db: Session, session_id: str) -> AssistantSession:
    binding = service.get_binding(db, session_id)
    if binding is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return binding


@router.get("/status")
async def assistant_status(_: None = Depends(local_only)):
    return await service.status()


@router.get("/sessions")
async def list_sessions(db: Session = Depends(get_db), _: None = Depends(local_only)):
    return {"items": await service.list_sessions(db), "feishu": service.feishu_mirror(db)}


@router.post("/sessions", status_code=201)
async def create_session(
    payload: SessionCreate, db: Session = Depends(get_db), _: None = Depends(local_only)
):
    if payload.task_id is not None:
        task = db.get(Task, payload.task_id)
        if task is None or task.deleted_at is not None:
            raise HTTPException(status_code=404, detail="任务不存在")
        binding = await _call(service.ensure_task_session(db, task))
    elif payload.as_task:
        if len((payload.title or "").strip()) < 2:
            raise HTTPException(status_code=400, detail="请填写任务名称")
        binding = await _call(
            service.create_task_session(db, payload.title or "", payload.category)
        )
    else:
        binding = await _call(service.create_free_session(db, (payload.title or "")[:80]))
    db.commit()
    return service.serialize_binding(db, binding, {"message_count": 0})


@router.post("/sessions/{session_id}/task", status_code=201)
async def convert_to_task(
    session_id: str,
    payload: SessionCreate,
    db: Session = Depends(get_db),
    _: None = Depends(local_only),
):
    """Make a loose conversation the conversation of a new task."""
    binding = _binding(db, session_id)
    if binding.task_id:
        raise HTTPException(status_code=409, detail="这个会话已经属于一个任务")
    if len((payload.title or "").strip()) < 2:
        raise HTTPException(status_code=400, detail="请填写任务名称")
    try:
        binding = await _call(
            service.convert_to_task(db, binding, payload.title or "", payload.category)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.commit()
    return service.serialize_binding(db, binding)


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(
    session_id: str, db: Session = Depends(get_db), _: None = Depends(local_only)
):
    binding = _binding(db, session_id)
    if binding.active_run_id and service.is_active(binding.last_status):
        raise HTTPException(status_code=400, detail="会话里有任务正在执行，不能删除")
    await _call(service.delete_free_session(db, binding))
    db.commit()


@router.get("/sessions/{session_id}/messages")
async def session_messages(
    session_id: str,
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
    _: None = Depends(local_only),
):
    binding = service.get_binding(db, session_id)
    mirror = service.feishu_mirror(db)
    if binding is None and (mirror is None or mirror["session_id"] != session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    items = await _call(service.load_messages(session_id))
    return {
        "items": items[-limit:],
        "session": service.serialize_binding(db, binding, {}) if binding else None,
        "readonly": binding is None,
    }


@router.post("/sessions/{session_id}/runs", status_code=202)
async def create_run(
    session_id: str,
    payload: RunCreate,
    db: Session = Depends(get_db),
    _: None = Depends(local_only),
):
    text = payload.text.strip()
    if not text and not payload.images:
        raise HTTPException(status_code=400, detail="消息内容为空")
    for image in payload.images:
        if not image.startswith("data:image/") or len(image) > MAX_IMAGE_CHARS:
            raise HTTPException(status_code=400, detail="图片格式不支持或过大")
    binding = _binding(db, session_id)
    try:
        return await service.send(db, binding, text or "请看这张图。", tuple(payload.images))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/runs/{run_id}")
async def run_status(run_id: str, _: None = Depends(local_only)):
    if not service.valid_session_id(run_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    return await _call(service.run_info(run_id))


@router.post("/runs/{run_id}/stop")
async def stop_run(run_id: str, db: Session = Depends(get_db), _: None = Depends(local_only)):
    if not service.valid_session_id(run_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    return await _call(service.stop(db, run_id))


@router.post("/runs/{run_id}/approval")
async def approval(run_id: str, payload: ApprovalChoice, _: None = Depends(local_only)):
    if not service.valid_session_id(run_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    if payload.choice not in APPROVAL_CHOICES:
        raise HTTPException(status_code=400, detail="审批选项无效")
    return await _call(service.respond(run_id, payload.choice, payload.request_id))


@router.post("/runs/{run_id}/clarify")
async def clarify(run_id: str, payload: ClarifyAnswer, _: None = Depends(local_only)):
    """Answer a question the agent asked while a run is waiting."""
    if not service.valid_session_id(run_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    return await _call(service.answer_clarify(run_id, payload.answer.strip(), payload.request_id))


def _sse(data: dict[str, Any]) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.get("/runs/{run_id}/events")
async def run_events(run_id: str, _: None = Depends(local_only)):
    """Live progress of one run; the run itself keeps going when this stream closes."""
    if not service.valid_session_id(run_id):
        raise HTTPException(status_code=404, detail="任务不存在")

    async def stream() -> AsyncIterator[str]:
        queue: asyncio.Queue = asyncio.Queue()

        async def pump() -> None:
            try:
                async for payload in hermes_client.stream_events(run_id):
                    await queue.put(payload)
            except Exception as exc:  # noqa: BLE001 - reported to the page
                await queue.put({"event": "workbench.error", "message": str(exc)})
            finally:
                await queue.put(None)

        task = asyncio.get_running_loop().create_task(pump())
        try:
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                if payload is None:
                    break
                if payload.get("event") == "workbench.error":
                    yield _sse({"type": "error", "message": payload.get("message")})
                    continue
                event = service.client_event(payload)
                if event and event["type"] == "done":
                    # Recorded before the page hears "done", so its next refresh
                    # already shows the conversation as idle.
                    await service.conclude_from_event(
                        run_id, str(event.get("status") or "completed"), str(event.get("output") or "")
                    )
                if event:
                    yield _sse(event)
            yield _sse({"type": "closed"})
        finally:
            task.cancel()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
