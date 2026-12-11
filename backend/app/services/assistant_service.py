"""Assistant conversations: task-bound Hermes sessions driven from the workbench.

The workbench decides what a task is (code, folder, status); Hermes only does
the work inside a session that the workbench created for that task. Runs are
executed by the gateway, so closing the page never stops them; a light watcher
keeps the binding's run state current while the backend is up.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_setting, session_scope
from ..models import (
    AssistantSession,
    DeliverableRoot,
    Project,
    SessionCache,
    Task,
    TaskEvent,
)
from ..schemas import TaskCreate
from .task_service import create_task
from . import hermes_client
from .hermes_client import HermesError
from .task_folders import ensure_task_folder

logger = logging.getLogger(__name__)

SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
# A first message that explicitly opens a new task, e.g. "新任务，做一份…".
NEW_TASK_PATTERN = re.compile(
    r"^\s*(?:新任务|新建任务|建立新任务|开始新任务)\s*[，,：:;；。\s]*([\s\S]+)"
)
STATUS_LABELS = {
    "todo": "待开始",
    "in_progress": "进行中",
    "done": "已完成",
    "cancelled": "已取消",
}
_POLL_SECONDS = 4.0
_UNREACHABLE_LIMIT = 45
_GIVE_UP_AFTER = 10
_watchers: dict[str, asyncio.Task] = {}


def valid_session_id(value: Any) -> bool:
    return isinstance(value, str) and bool(SESSION_ID_PATTERN.match(value))


def is_active(status: Any) -> bool:
    return status in hermes_client.ACTIVE_STATUSES


def new_task_title(text: str) -> str | None:
    """The task name when a first message explicitly opens a new task, else None."""
    match = NEW_TASK_PATTERN.match(text or "")
    if not match:
        return None
    raw = match.group(1)
    full = re.sub(r"\s+", " ", raw).strip(" ，,。；;")
    # Only the first sentence becomes the name; the rest stays the instruction.
    head = re.sub(r"\s+", " ", re.split(r"[。；;\n]", raw)[0]).strip(" ，,。；;")
    title = head if len(head) >= 4 else full
    return title[:40] if len(title) >= 2 else None


# ---------------------------------------------------------------- connection


async def status() -> dict[str, Any]:
    health = await hermes_client.health()
    return {
        "url": hermes_client.base_url(),
        "key_present": bool(hermes_client.api_key()),
        **health,
    }


# ---------------------------------------------------------------- sessions


def feishu_mirror(db: Session) -> dict[str, Any] | None:
    """The Feishu conversation the workbench mirrors (read-only)."""
    target = get_setting(db, "notify.target") or ""
    chat_id = target.split(":", 1)[1] if ":" in target else ""
    statement = select(SessionCache).where(SessionCache.source == "feishu")
    if chat_id:
        statement = statement.where(SessionCache.chat_id == chat_id)
    row = db.scalar(statement.order_by(SessionCache.last_activity_at.desc()).limit(1))
    if row is None:
        return None
    return {
        "session_id": row.id,
        "title": row.title or "飞书会话",
        "message_count": row.message_count,
        "last_activity_at": row.last_activity_at,
    }


def serialize_binding(
    db: Session, binding: AssistantSession, remote: dict[str, Any] | None = None
) -> dict[str, Any]:
    task = db.get(Task, binding.task_id) if binding.task_id else None
    if task is not None and task.deleted_at is not None:
        task = None
    running = bool(binding.active_run_id) and is_active(binding.last_status)
    return {
        "session_id": binding.hermes_session_id,
        "task_id": task.id if task else None,
        "task_code": task.code if task else None,
        "task_title": task.title if task else None,
        "task_status": task.status if task else None,
        "title": binding.title,
        "bound": task is not None,
        "running": running,
        "active_run_id": binding.active_run_id if running else None,
        "last_status": binding.last_status,
        "message_count": (remote or {}).get("message_count"),
        "exists": remote is not None,
        "last_activity_at": binding.last_activity_at,
        "created_at": binding.created_at,
    }


async def list_sessions(db: Session) -> list[dict[str, Any]]:
    bindings = list(
        db.scalars(
            select(AssistantSession).order_by(AssistantSession.last_activity_at.desc())
        )
    )
    try:
        remote = {str(s.get("id")): s for s in await hermes_client.list_sessions()}
    except HermesError:
        # The gateway may be down: still show the bound sessions.
        remote = {b.hermes_session_id: {} for b in bindings}
    for binding in bindings:
        run_id = binding.active_run_id
        if run_id and is_active(binding.last_status) and run_id not in _watchers:
            # The watcher of this run is gone (restart, busy database): follow it again.
            start_watcher(run_id)
    return [
        serialize_binding(db, b, remote.get(b.hermes_session_id))
        for b in bindings
        if b.hermes_session_id in remote
    ]


def get_binding(db: Session, session_id: str) -> AssistantSession | None:
    if not valid_session_id(session_id):
        return None
    return db.scalar(
        select(AssistantSession).where(
            AssistantSession.hermes_session_id == session_id
        )
    )


async def ensure_task_session(db: Session, task: Task) -> AssistantSession:
    """Each task has exactly one conversation, titled with its code and name."""
    existing = db.scalar(
        select(AssistantSession).where(AssistantSession.task_id == task.id)
    )
    if existing is not None:
        return existing
    title = f"{task.code} {task.title}".strip()[:120]
    try:
        session_id = await hermes_client.create_session(title)
    except HermesError as exc:
        if exc.code != "invalid_title":
            raise
        title = f"{title[:100]} {int(time.time())}"
        session_id = await hermes_client.create_session(title)
    binding = AssistantSession(
        hermes_session_id=session_id, task_id=task.id, title=title
    )
    db.add(binding)
    db.flush()
    return binding


async def create_free_session(db: Session, title: str = "") -> AssistantSession:
    name = (title or "临时对话").strip()[:80]
    # Hermes requires unique titles; the stamp also tells conversations apart.
    session_id = await hermes_client.create_session(
        f"{name} {time.strftime('%m%d-%H%M%S')}"
    )
    binding = AssistantSession(hermes_session_id=session_id, task_id=None, title=name)
    db.add(binding)
    db.flush()
    return binding


def _new_task(
    db: Session, title: str, category: str | None = None, *, started_at: float | None = None
) -> Task:
    other = db.scalar(select(Project).where(Project.name == "其他"))
    return create_task(
        db,
        TaskCreate(
            title=title.strip()[:300],
            project_id=other.id if other else None,
            status="in_progress" if started_at else "todo",
            started_at=started_at,
            category=(category or "其他").strip()[:40] or "其他",
        ),
        actor="me",
        source_event="created",
        source_excerpt="通过 AI 助手创建",
    )


async def create_task_session(
    db: Session, title: str, category: str | None = None
) -> AssistantSession:
    """A new task and its conversation in one step."""
    return await ensure_task_session(db, _new_task(db, title, category))


async def convert_to_task(
    db: Session, binding: AssistantSession, title: str, category: str | None = None
) -> AssistantSession:
    """Turn a loose conversation into a task's conversation and name it accordingly."""
    if binding.task_id:
        raise ValueError("这个会话已经属于一个任务")
    title = title.strip()
    if len(title) < 2:
        raise ValueError("任务名称太短")
    task = _new_task(
        db, title, category, started_at=binding.created_at if binding.last_status else None
    )
    session_title = f"{task.code} {task.title}".strip()[:120]
    binding.task_id = task.id
    binding.title = session_title
    db.flush()
    try:
        await hermes_client.rename_session(binding.hermes_session_id, session_title)
    except HermesError as exc:
        # The binding is what matters; a stale name in Hermes is only cosmetic.
        logger.warning("could not rename Hermes session %s: %s", binding.hermes_session_id, exc)
    return binding


async def delete_free_session(db: Session, binding: AssistantSession) -> None:
    """Only conversations without a task can be removed."""
    if binding.task_id:
        raise ValueError("任务会话属于对应的任务，不能单独删除")
    await hermes_client.delete_session(binding.hermes_session_id)
    db.delete(binding)
    db.flush()


# ---------------------------------------------------------------- runs


def task_instructions(task: Task, folder: str | None) -> str:
    """Per-run system text: the workbench tells Hermes which task it is working on."""
    lines = [
        "【任务管理工作台 · 当前任务】",
        f"任务编号：{task.code}",
        f"任务名称：{task.title}",
        f"任务状态：{STATUS_LABELS.get(task.status or '', task.status)}",
    ]
    if folder:
        lines.append(f"交付物目录：{folder}")
    lines += [
        "约定：",
        "1. 交付物只写入上述目录，不要新建、改名或猜测任务文件夹。",
        "2. 不要创建新的任务编号。",
        "3. 不要输出 [[WB_START]]、[[WB_DONE]] 之类的工作台标记；任务是否完成由我在工作台里标记。",
    ]
    return "\n".join(lines)


async def send(
    db: Session, binding: AssistantSession, text: str, images: tuple[str, ...] = ()
) -> dict[str, Any]:
    if binding.active_run_id and is_active(binding.last_status):
        raise ValueError("这个会话里有任务正在执行，请等它结束或先停止")
    instructions = ""
    task = db.get(Task, binding.task_id) if binding.task_id else None
    if task is not None and task.deleted_at is None:
        folder = ensure_task_folder(db, task)
        if task.status == "todo":
            task.status = "in_progress"
            task.started_at = task.started_at or time.time()
            db.add(
                TaskEvent(
                    task_id=task.id,
                    type="status_changed",
                    from_value="todo",
                    to_value="in_progress",
                    note="通过 AI 助手开始执行",
                    actor="me",
                )
            )
        instructions = task_instructions(task, str(folder) if folder else None)
    run = await hermes_client.create_run(
        binding.hermes_session_id, text, images, instructions
    )
    now = time.time()
    binding.active_run_id = run["run_id"]
    binding.run_started_at = now
    binding.last_status = run.get("status") or "started"
    binding.last_activity_at = now
    db.commit()
    start_watcher(run["run_id"])
    return {"run_id": run["run_id"], "status": binding.last_status}


async def run_info(run_id: str) -> dict[str, Any]:
    if not valid_session_id(run_id):
        raise ValueError("任务编号无效")
    info = await hermes_client.run_status(run_id)
    return {
        "run_id": run_id,
        "status": info.get("status"),
        "active": is_active(info.get("status")),
        "pending_controls": info.get("pending_controls") or [],
    }


async def stop(db: Session, run_id: str) -> dict[str, Any]:
    result = await hermes_client.stop_run(run_id)
    binding = db.scalar(
        select(AssistantSession).where(AssistantSession.active_run_id == run_id)
    )
    if binding is not None and not is_active(result.get("status")):
        binding.active_run_id = None
        binding.last_status = result.get("status") or "cancelled"
        db.commit()
    return {"run_id": run_id, "status": result.get("status")}


async def _pending_control(
    run_id: str, kind: str, request_id: str | None = None
) -> tuple[dict[str, Any], Any]:
    """The prompt the run is parked on. Hermes matches an answer to the exact
    prompt id and execution generation, so both are read from the run status."""
    info = await hermes_client.run_status(run_id)
    controls = [
        control
        for control in (info.get("pending_controls") or [])
        if control.get("kind") == kind
    ]
    if request_id:
        wanted = str(request_id)
        controls = [
            control
            for control in controls
            if str(control.get("prompt_id") or control.get("request_id") or "") == wanted
        ]
    if not controls:
        raise HermesError(409, "没有待处理的确认（可能已超时）", "not_pending")
    return controls[0], info.get("execution_generation")


async def respond(
    run_id: str, choice: str, request_id: str | None = None
) -> dict[str, Any]:
    control, generation = await _pending_control(run_id, "approval", request_id)
    prompt_id = control.get("prompt_id") or control.get("request_id")
    if generation is None:
        body: dict[str, Any] = {"choice": choice}
        if prompt_id:
            body["request_id"] = prompt_id
    else:
        body = {
            "request_id": prompt_id,
            "execution_generation": generation,
            "choice": choice,
        }
    return await hermes_client.respond_approval(run_id, body)


async def answer_clarify(
    run_id: str, answer: str, request_id: str | None = None
) -> dict[str, Any]:
    control, generation = await _pending_control(run_id, "clarify", request_id)
    return await hermes_client.respond_clarify(
        run_id,
        {
            "request_id": control.get("prompt_id") or control.get("request_id"),
            "execution_generation": generation,
            "answer": answer,
        },
    )


# ---------------------------------------------------------------- watcher


def _index_task_outputs(task_id: int, since: float) -> None:
    """Register the finished documents a run produced in its task's folder."""
    from .task_outputs import register_new_outputs

    try:
        with session_scope() as db:
            task = db.get(Task, task_id)
            if task is not None and task.deleted_at is None:
                register_new_outputs(db, task, since)
    except Exception as exc:  # noqa: BLE001 - the next scan registers them instead
        logger.warning("could not register outputs of task %s: %s", task_id, exc.__class__.__name__)


def _rescan_outputs() -> None:
    """Index files the run produced so they show up in the file views."""
    from .file_service import scan_root

    try:
        with session_scope() as db:
            root = db.scalar(
                select(DeliverableRoot).where(
                    DeliverableRoot.enabled.is_(True),
                    DeliverableRoot.label.like("%Hermes 输出%"),
                )
            )
            if root is not None:
                scan_root(db, root)
    except Exception as exc:  # noqa: BLE001 - indexing is refreshed on the next scan anyway
        logger.warning("could not refresh the file index after a run: %s", exc.__class__.__name__)


async def _last_assistant_text(session_id: str) -> str:
    try:
        items = await hermes_client.session_messages(session_id)
    except HermesError:
        return ""
    for item in reversed(items):
        if item.get("role") != "assistant":
            continue
        text = item.get("content")
        if isinstance(text, str) and text.strip():
            return text.strip()
    return ""


def _record_finish(
    db: Session, binding: AssistantSession, status: str, summary: str
) -> None:
    binding.active_run_id = None
    binding.last_status = status
    binding.last_activity_at = time.time()
    task = db.get(Task, binding.task_id) if binding.task_id else None
    if status == "completed" and summary and task is not None and task.deleted_at is None:
        db.add(
            TaskEvent(
                task_id=task.id,
                type="ai_note",
                note=f"[执行] {summary[:400]}",
                actor="ai",
            )
        )


async def conclude_from_event(run_id: str, status: str, output: str) -> None:
    """A page watching the run saw it end: record that now, not at the next poll."""
    bound = False
    task_id: int | None = None
    since = 0.0
    try:
        with session_scope() as db:
            binding = db.scalar(
                select(AssistantSession).where(AssistantSession.active_run_id == run_id)
            )
            if binding is None:
                return
            bound = binding.task_id is not None
            task_id, since = binding.task_id, binding.run_started_at or 0
            _record_finish(db, binding, status, output)
    except Exception as exc:  # noqa: BLE001 - the watcher records the outcome instead
        logger.warning("could not record run %s from its event stream: %s", run_id, exc.__class__.__name__)
        return
    if bound and task_id is not None:
        asyncio.get_running_loop().run_in_executor(
            None, _index_task_outputs, task_id, since or time.time() - 3600
        )


async def _watch(run_id: str) -> None:
    """Poll one run until it ends, then record the outcome on its binding."""
    unreachable = failures = 0
    while True:
        finished = bound = False
        task_id: int | None = None
        since = 0.0
        try:
            with session_scope() as db:
                binding = db.scalar(
                    select(AssistantSession).where(
                        AssistantSession.active_run_id == run_id
                    )
                )
                if binding is None:
                    return
                bound = binding.task_id is not None
                info: dict[str, Any]
                try:
                    info = await hermes_client.run_status(run_id)
                except HermesError as exc:
                    if exc.code == "unreachable" and unreachable + 1 < _UNREACHABLE_LIMIT:
                        unreachable += 1
                        info = {}
                    elif exc.status == 404:
                        info = {"status": "lost"}
                    else:
                        logger.warning("assistant watcher: %s", exc)
                        info = {"status": "unknown"}
                else:
                    unreachable = 0
                status = info.get("status")
                if status:
                    binding.last_status = status
                finished = status is not None and not is_active(status)
                if finished:
                    task_id, since = binding.task_id, binding.run_started_at or 0
                    summary = ""
                    task = db.get(Task, binding.task_id) if binding.task_id else None
                    if status == "completed" and task is not None and task.deleted_at is None:
                        summary = await _last_assistant_text(binding.hermes_session_id)
                    _record_finish(db, binding, status, summary)
            failures = 0
        except Exception as exc:  # noqa: BLE001 - a busy database must not end the watch
            # Nothing was committed, so the outcome is still unrecorded.
            finished = bound = False
            failures += 1
            if failures >= _GIVE_UP_AFTER:
                logger.error("assistant watcher gave up on %s", run_id, exc_info=True)
                return
            logger.warning("assistant watcher will retry for %s: %s", run_id, exc.__class__.__name__)
        if not finished:
            await asyncio.sleep(_POLL_SECONDS)
            continue
        if bound and task_id is not None:
            # Runs do not wait for this: only register the files afterwards.
            asyncio.get_running_loop().run_in_executor(
                None, _index_task_outputs, task_id, since or time.time() - 3600
            )
        return


def start_watcher(run_id: str) -> None:
    task = _watchers.get(run_id)
    if task is not None and not task.done():
        return

    def _done(finished: asyncio.Task) -> None:
        _watchers.pop(run_id, None)
        if not finished.cancelled() and finished.exception() is not None:
            logger.error(
                "assistant watcher crashed for %s",
                run_id,
                exc_info=finished.exception(),
            )

    task = asyncio.get_running_loop().create_task(_watch(run_id))
    task.add_done_callback(_done)
    _watchers[run_id] = task


def resume_watchers() -> int:
    """After a backend restart, keep following runs that were still executing."""
    with session_scope() as db:
        run_ids = list(
            db.scalars(
                select(AssistantSession.active_run_id).where(
                    AssistantSession.active_run_id.is_not(None)
                )
            )
        )
    for run_id in run_ids:
        if valid_session_id(run_id):
            start_watcher(run_id)
    return len(run_ids)


async def shutdown_watchers() -> None:
    for task in list(_watchers.values()):
        task.cancel()
    await hermes_client.aclose()


# ---------------------------------------------------------------- presentation


def client_event(payload: dict[str, Any]) -> dict[str, Any] | None:
    """One Hermes run event in the small shape the chat page renders."""
    kind = str(payload.get("event") or "")
    if kind == "message.delta":
        return {"type": "delta", "text": str(payload.get("delta") or "")}
    if kind in ("tool.started", "tool.completed"):
        if payload.get("error"):
            state = "error"
        else:
            state = "started" if kind.endswith("started") else "completed"
        return {
            "type": "tool",
            "state": state,
            "id": str(payload.get("tool_call_id") or kind),
            "tool": str(payload.get("tool") or "tool"),
            "preview": str(payload.get("preview") or "")[:300],
        }
    if kind == "approval.request":
        return {
            "type": "approval",
            "request_id": payload.get("request_id"),
            "command": str(payload.get("command") or "")[:600],
            "description": str(payload.get("description") or "")[:600],
            "choices": list(payload.get("choices") or ["once", "deny"]),
        }
    if kind == "clarify.request":
        return {
            "type": "clarify",
            "request_id": payload.get("request_id") or payload.get("prompt_id"),
            "question": str(payload.get("question") or "")[:1000],
            "choices": [str(item) for item in (payload.get("choices") or []) if str(item).strip()][:12],
            "multi_select": bool(payload.get("multi_select")),
        }
    if kind in ("approval.settled", "clarify.settled"):
        # Answered or timed out elsewhere: drop the card.
        return {"type": "settled", "kind": kind.split(".", 1)[0]}
    if kind in hermes_client.TERMINAL_EVENTS:
        return {
            "type": "done",
            "status": kind.split(".", 1)[1],
            "output": str(payload.get("output") or ""),
            "interrupted": bool(payload.get("interrupted")),
            "error": payload.get("error"),
        }
    return None


MEDIA_TAG = re.compile(r"MEDIA:[^\s]+", re.IGNORECASE)
ATTACHMENT_RUN = re.compile(r"(?:\s*\[附件\])+")


def _content_text(content: Any) -> str:
    if isinstance(content, list):
        parts = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if str(part.get("type") or "").endswith("image"):
                parts.append("[图片]")
            else:
                parts.append(str(part.get("text") or ""))
        content = "".join(parts)
    if not isinstance(content, str):
        return ""
    # Attachments Hermes sent are written as MEDIA:<path>; show a short marker instead.
    return ATTACHMENT_RUN.sub("[附件] ", MEDIA_TAG.sub("[附件]", content)).rstrip()


_TOOL_OUTPUT_PREFIX = re.compile(r'^\{\s*"output"\s*:\s*"')


def _tool_text(text: str) -> str:
    """Show a terminal result as text instead of its wrapped JSON."""
    if not _TOOL_OUTPUT_PREFIX.match(text):
        return text
    body = _TOOL_OUTPUT_PREFIX.sub("", text).rstrip('"} \r\n')
    for escaped, plain in (("\\r\\n", "\n"), ("\\n", "\n"), ('\\"', '"'), ("\\\\", "\\")):
        body = body.replace(escaped, plain)
    return body


def normalize_messages(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Transcript rows -> chat messages; empty assistant tool-call carriers are dropped."""
    out: list[dict[str, Any]] = []
    for item in items:
        role = item.get("role")
        if role not in ("user", "assistant", "tool"):
            continue
        text = _content_text(item.get("content")).strip()
        if role == "tool":
            text = _tool_text(text)
            out.append(
                {
                    "role": "tool",
                    "id": str(item.get("id")),
                    "tool": str(item.get("tool_name") or "tool"),
                    "text": text[:400],
                    "timestamp": item.get("timestamp"),
                }
            )
            continue
        if not text:
            continue
        out.append(
            {
                "role": role,
                "id": str(item.get("id")),
                "text": text,
                "timestamp": item.get("timestamp"),
            }
        )
    return out


async def load_messages(session_id: str) -> list[dict[str, Any]]:
    return normalize_messages(await hermes_client.session_messages(session_id))
