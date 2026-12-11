from __future__ import annotations

import time

from app.models import (
    DeliverableRoot,
    MessageCache,
    PendingConfirmation,
    SessionCache,
    SyncState,
    Task,
)
from app.services import confirmation_service, intent_service

INSTRUCTION = "开始任务：分析研究这个HTML，拆解、深度分析能否做出这种HTML，先分析并输出内容"
MARKER_TITLE = "锐普HTML演示拆解与复刻评估"


def _setup(db, monkeypatch, tmp_path=None):
    if tmp_path is not None:
        (tmp_path / "documents").mkdir()
        db.add(DeliverableRoot(label="Hermes 输出", path=str(tmp_path), enabled=True, depth=4))
    now = time.time()
    for key in ("intent_cursor.message_id", "agent_marker_cursor.message_id", "confirm_cursor.message_id"):
        db.add(SyncState(key=key, value="0"))
    db.add(SessionCache(id="session-link", source="feishu", chat_id="oc_link", chat_type="dm", last_activity_at=now))
    sent: list[str] = []
    monkeypatch.setattr(intent_service, "send_text", lambda _db, text, **kwargs: sent.append(text) or {"ok": True})
    monkeypatch.setattr(confirmation_service, "send_text", lambda _db, text, **kwargs: sent.append(text) or {"ok": True})
    # No model call: the explicit command form decides the intent and the title.
    monkeypatch.setattr(intent_service.config, "get_secret", lambda name: None)
    return now, sent


def _message(db, message_id, role, content, timestamp):
    db.add(
        MessageCache(
            hermes_message_id=message_id,
            session_id="session-link",
            role=role,
            content=content,
            content_hash=f"hash-{message_id}",
            timestamp=timestamp,
        )
    )
    db.commit()


def _release(db, confirmation, now):
    confirmation.payload = {**(confirmation.payload or {}), "hold_until": now - 1}
    db.commit()
    intent_service.release_held_questions(db)


def test_marker_that_answers_the_users_join_keeps_that_one_task(db, tmp_path, monkeypatch):
    now, sent = _setup(db, monkeypatch, tmp_path)
    # The task is named with a long sentence, as a classified intent often is.
    _message(
        db,
        8001,
        "user",
        "开始任务：认真分析研究这个HTML文件并拆解其中的实现方式与深度评估能否做出这种HTML效果",
        now - 300,
    )
    intent_service.scan_intents(db)
    confirmation = db.query(PendingConfirmation).filter_by(kind="start_task").one()
    _release(db, confirmation, now)
    # (the question is asked and answered after it was created)
    # Stored after the reply it triggered, as the conversation log does it.
    _message(db, 8010, "user", "加入", now + 1)
    confirmation_service.scan_replies(db)
    task = db.query(Task).one()

    # Hermes answers 「加入」 and names the work differently than the task was named.
    _message(db, 8003, "assistant", f"拆完了，源码逐段读过。\n[[WB_START: {MARKER_TITLE}]]", now + 2)
    result = intent_service.scan_agent_markers(db)
    # A second marker for the same work in the next reply changes nothing.
    _message(db, 8004, "assistant", f"已按补录方式发出标记。\n[[WB_ADD: {MARKER_TITLE}]]", now + 3)
    second = intent_service.scan_agent_markers(db)
    db.commit()

    assert db.query(Task).count() == 1 and task.id == db.query(Task).one().id
    assert task.title == MARKER_TITLE
    assert result["linked"] == 1 and result["starts"] == 0 and second["linked"] == 0
    assert (tmp_path / "documents" / f"T0001-{MARKER_TITLE}").is_dir()
    summaries = [text for text in sent if "工作台已同步" in text]
    assert len(summaries) == 1
    assert f"T0001《{MARKER_TITLE}》（开始标记已归入）" in summaries[0]


def test_hermes_marker_cancels_the_held_question(db, monkeypatch):
    now, sent = _setup(db, monkeypatch)
    _message(db, 8101, "user", "新任务：按附件做2027年部门培训需求提报", now - 200)
    intent_service.scan_intents(db)
    confirmation = db.query(PendingConfirmation).filter_by(kind="start_task").one()

    assert confirmation.status == "held" and not any("检测到新任务" in text for text in sent)

    _message(db, 8102, "assistant", "结论先行。\n[[WB_START: 2027年部门培训需求提报]]", now + 1)
    intent_service.scan_agent_markers(db)
    db.commit()

    assert confirmation.status == "rejected"
    assert db.query(Task).count() == 1
    assert db.query(Task).one().title == "2027年部门培训需求提报"
    assert not any("检测到新任务" in text for text in sent)


def test_late_join_answer_joins_the_task_the_marker_created(db, monkeypatch):
    now, sent = _setup(db, monkeypatch)
    _message(db, 8201, "user", INSTRUCTION, now - 300)
    intent_service.scan_intents(db)
    confirmation = db.query(PendingConfirmation).filter_by(kind="start_task").one()
    _release(db, confirmation, now)
    _message(db, 8202, "assistant", f"拆完了。\n[[WB_START: {MARKER_TITLE}]]", now + 1)
    intent_service.scan_agent_markers(db)
    # The question had already gone out; the user answers it after the marker.
    _message(db, 8203, "user", "1. 加入\n2. 内部选取1个", now + 2)
    confirmation_service.scan_replies(db)
    db.commit()

    assert db.query(Task).count() == 1
    assert db.query(Task).one().title == MARKER_TITLE
    # The marker already answered the question; the late answer is a no-op.
    assert confirmation.status == "rejected"
    assert not any("已加入工作台" in text for text in sent)
