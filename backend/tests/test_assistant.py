from __future__ import annotations

import asyncio
import contextlib

import pytest

from app.models import AssistantSession, TaskEvent
from app.schemas import TaskCreate
from app.services import assistant_service as service
from app.services.task_service import create_task


def _use_test_db(monkeypatch, db):
    @contextlib.contextmanager
    def scope():
        yield db
        db.commit()

    monkeypatch.setattr(service, "session_scope", scope)


def test_normalize_messages_drops_empty_assistant_rows():
    rows = [
        {"id": 1, "role": "session_meta", "content": "x"},
        {"id": 2, "role": "user", "content": "做一页材料", "timestamp": 1.0},
        {"id": 3, "role": "assistant", "content": "", "timestamp": 2.0},
        {"id": 4, "role": "tool", "tool_name": "terminal", "content": "ok", "timestamp": 3.0},
        {"id": 5, "role": "user", "content": [{"type": "input_text", "text": "看图"}, {"type": "input_image"}], "timestamp": 4.0},
        {"id": 6, "role": "assistant", "content": "好了", "timestamp": 5.0},
    ]

    items = service.normalize_messages(rows)

    assert [item["role"] for item in items] == ["user", "tool", "user", "assistant"]
    assert items[1]["tool"] == "terminal"
    assert items[2]["text"] == "看图[图片]"
    wrapped = service.normalize_messages(
        [{"id": 9, "role": "tool", "tool_name": "terminal", "content": '{"output": "line1\\r\\nline2\\n"}'}]
    )
    assert wrapped[0]["text"] == "line1\nline2\n"


def test_client_event_shapes():
    assert service.client_event({"event": "message.delta", "delta": "你"}) == {"type": "delta", "text": "你"}
    tool = service.client_event({"event": "tool.started", "tool": "terminal", "preview": "ls", "tool_call_id": "c1"})
    assert tool == {"type": "tool", "state": "started", "id": "c1", "tool": "terminal", "preview": "ls"}
    assert service.client_event({"event": "tool.completed", "tool": "terminal", "error": True})["state"] == "error"
    approval = service.client_event({"event": "approval.request", "command": "rm x", "choices": ["once", "deny"], "request_id": "r1"})
    assert approval["type"] == "approval" and approval["request_id"] == "r1"
    done = service.client_event({"event": "run.completed", "output": "完成"})
    assert done == {"type": "done", "status": "completed", "output": "完成", "interrupted": False, "error": None}
    assert service.client_event({"event": "reasoning.delta"}) is None


def test_task_instructions_names_code_and_folder(db):
    task = create_task(db, TaskCreate(title="测试任务"))
    db.commit()

    text = service.task_instructions(task, r"F:\out\T0001-测试任务")

    assert "任务编号：T0001" in text
    assert r"F:\out\T0001-测试任务" in text
    assert "不要创建新的任务编号" in text


def test_one_conversation_per_task(db, monkeypatch):
    calls: list[str] = []

    async def fake_create(title: str) -> str:
        calls.append(title)
        return f"api_{len(calls)}"

    monkeypatch.setattr(service.hermes_client, "create_session", fake_create)
    task = create_task(db, TaskCreate(title="一任务一会话"))
    db.commit()

    first = asyncio.run(service.ensure_task_session(db, task))
    second = asyncio.run(service.ensure_task_session(db, task))

    assert first is second
    assert calls == ["T0001 一任务一会话"]
    assert db.query(AssistantSession).count() == 1


def test_send_starts_the_task_and_blocks_a_second_run(db, monkeypatch):
    async def fake_run(session_id, text, images=(), instructions=""):
        return {"run_id": "run_1", "status": "started"}

    monkeypatch.setattr(service.hermes_client, "create_run", fake_run)
    monkeypatch.setattr(service, "start_watcher", lambda run_id: None)
    task = create_task(db, TaskCreate(title="待开始的任务"))
    db.commit()
    binding = AssistantSession(hermes_session_id="api_1", task_id=task.id, title="T0001 待开始的任务")
    db.add(binding)
    db.commit()

    result = asyncio.run(service.send(db, binding, "开始做"))

    assert result == {"run_id": "run_1", "status": "started"}
    assert task.status == "in_progress"
    assert binding.active_run_id == "run_1"
    with pytest.raises(ValueError):
        asyncio.run(service.send(db, binding, "再来一次"))


def test_watcher_records_a_finished_run(db, monkeypatch):
    async def fake_status(run_id: str):
        return {"run_id": run_id, "status": "completed"}

    async def fake_last_text(session_id: str) -> str:
        return "材料已生成"

    _use_test_db(monkeypatch, db)
    monkeypatch.setattr(service.hermes_client, "run_status", fake_status)
    monkeypatch.setattr(service, "_last_assistant_text", fake_last_text)
    monkeypatch.setattr(service, "_rescan_outputs", lambda: None)
    monkeypatch.setattr(service, "_index_task_outputs", lambda task_id, since: None)
    task = create_task(db, TaskCreate(title="执行中的任务"))
    db.commit()
    db.add(AssistantSession(hermes_session_id="api_1", task_id=task.id, title="t", active_run_id="run_1", last_status="started"))
    db.commit()

    async def scenario() -> None:
        service.start_watcher("run_1")
        await service._watchers["run_1"]

    asyncio.run(scenario())
    db.expire_all()

    binding = db.query(AssistantSession).one()
    assert binding.active_run_id is None
    assert binding.last_status == "completed"
    notes = [event.note for event in db.query(TaskEvent).filter(TaskEvent.type == "ai_note")]
    assert notes == ["[执行] 材料已生成"]


def test_send_hands_hermes_the_started_status(db, monkeypatch):
    seen: dict[str, str] = {}

    async def fake_run(session_id, text, images=(), instructions=""):
        seen["instructions"] = instructions
        return {"run_id": "run_2", "status": "started"}

    monkeypatch.setattr(service.hermes_client, "create_run", fake_run)
    monkeypatch.setattr(service, "start_watcher", lambda run_id: None)
    task = create_task(db, TaskCreate(title="状态一致性"))
    db.commit()
    binding = AssistantSession(hermes_session_id="api_2", task_id=task.id, title="t")
    db.add(binding)
    db.commit()

    asyncio.run(service.send(db, binding, "开始"))

    assert "任务状态：进行中" in seen["instructions"]


def test_new_task_title_only_for_explicit_openers():
    assert service.new_task_title("新任务，创建一份html格式的，关于济南西江华府楼盘的介绍") == (
        "创建一份html格式的，关于济南西江华府楼盘的介绍"
    )
    assert service.new_task_title("建立新任务：整理客户清单\n要求按区域分") == "整理客户清单"
    assert service.new_task_title("新任务，UI自测新建任务。不要调用任何工具，只回复一行") == "UI自测新建任务"
    assert service.new_task_title("测试用，建立新任务：test20261211") is None
    assert service.new_task_title("帮我把这份材料改成三页") is None
    assert service.new_task_title("新任务") is None


def test_convert_names_the_conversation_after_the_task(db, monkeypatch):
    renamed: list[tuple[str, str]] = []

    async def fake_rename(session_id: str, title: str) -> None:
        renamed.append((session_id, title))

    monkeypatch.setattr(service.hermes_client, "rename_session", fake_rename)
    db.add(AssistantSession(hermes_session_id="api_9", task_id=None, title="临时对话", last_status="completed"))
    db.commit()
    binding = db.query(AssistantSession).one()

    asyncio.run(service.convert_to_task(db, binding, "西江华府楼盘介绍"))

    task = db.get(__import__("app.models", fromlist=["Task"]).Task, binding.task_id)
    assert task.code == "T0001" and task.title == "西江华府楼盘介绍"
    assert binding.title == "T0001 西江华府楼盘介绍"
    assert task.status == "in_progress"  # the conversation already ran
    assert renamed == [("api_9", "T0001 西江华府楼盘介绍")]
    with pytest.raises(ValueError):
        asyncio.run(service.convert_to_task(db, binding, "再来一个"))


def test_watcher_survives_a_busy_database(db, monkeypatch):
    async def fake_status(run_id: str):
        return {"run_id": run_id, "status": "completed"}

    attempts: list[int] = []

    @contextlib.contextmanager
    def flaky_scope():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("database is locked")
        yield db
        db.commit()

    monkeypatch.setattr(service, "session_scope", flaky_scope)
    monkeypatch.setattr(service.hermes_client, "run_status", fake_status)
    monkeypatch.setattr(service, "_last_assistant_text", fake_last_text)
    monkeypatch.setattr(service, "_rescan_outputs", lambda: None)
    # Runs in a worker thread against the real database; not part of this test.
    monkeypatch.setattr(service, "_index_task_outputs", lambda task_id, since: None)
    monkeypatch.setattr(service, "_POLL_SECONDS", 0.05)
    db.add(AssistantSession(hermes_session_id="api_1", task_id=None, title="t", active_run_id="run_x", last_status="started"))
    db.commit()

    async def scenario() -> None:
        service.start_watcher("run_x")
        await asyncio.wait_for(service._watchers["run_x"], timeout=10)

    asyncio.run(scenario())
    db.expire_all()

    assert len(attempts) >= 2
    assert db.query(AssistantSession).one().active_run_id is None
    db.query(AssistantSession).delete()
    db.commit()


async def fake_last_text(session_id: str) -> str:
    return ""


def test_approval_answer_names_the_exact_prompt(db, monkeypatch):
    sent: list[dict] = []

    async def fake_status(run_id: str):
        pending = (
            [{"kind": "approval", "prompt_id": "p1", "command": "rm x", "choices": ["once", "deny"]}]
            if run_id == "run_1"
            else []
        )
        return {"status": "waiting_for_approval", "execution_generation": 3, "pending_controls": pending}

    async def fake_approval(run_id: str, body: dict) -> dict:
        sent.append(body)
        return {"resolved": 1}

    monkeypatch.setattr(service.hermes_client, "run_status", fake_status)
    monkeypatch.setattr(service.hermes_client, "respond_approval", fake_approval)

    asyncio.run(service.respond("run_1", "once"))

    assert sent == [{"request_id": "p1", "execution_generation": 3, "choice": "once"}]
    with pytest.raises(service.hermes_client.HermesError) as refused:
        asyncio.run(service.respond("run_2", "once"))
    assert refused.value.code == "not_pending"


def test_waiting_on_the_user_is_still_a_running_run():
    from app.services.hermes_client import ACTIVE_STATUSES, TERMINAL_EVENTS

    assert "waiting_for_approval" in ACTIVE_STATUSES and "stopping" in ACTIVE_STATUSES
    assert not (ACTIVE_STATUSES & set(TERMINAL_EVENTS))
    assert service.client_event({"event": "clarify.request", "prompt_id": "c1", "question": "用哪个版本？", "choices": ["v1", "v2"]}) == {
        "type": "clarify", "request_id": "c1", "question": "用哪个版本？", "choices": ["v1", "v2"], "multi_select": False}
    assert service.client_event({"event": "approval.settled"}) == {"type": "settled", "kind": "approval"}


def test_media_placeholders_become_a_short_marker():
    items = service.normalize_messages(
        [
            {"id": 1, "role": "assistant", "content": "报告在这里\nMEDIA:F:\\out\\a.pdf\nMEDIA:F:\\out\\b.png", "timestamp": 1.0},
            {"id": 2, "role": "assistant", "content": "纯文字回复", "timestamp": 2.0},
        ]
    )
    assert items[0]["text"] == "报告在这里[附件]"
    assert items[1]["text"] == "纯文字回复"
