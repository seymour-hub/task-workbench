from __future__ import annotations

import os
import time

import pytest

from app.models import Deliverable, DeliverableRoot, MessageCache
from app.schemas import TaskCreate
from app.services import task_outputs
from app.services.task_folders import ensure_task_folder
from app.services.task_service import create_task


@pytest.fixture(autouse=True)
def _system_temp_folder_is_not_a_process_folder(monkeypatch):
    """The classifier ignores files under a folder called temp/tmp; pytest's own
    scratch directory has that name, so drop those two names for these tests."""
    from app.services import deliverable_rules

    monkeypatch.setattr(
        deliverable_rules,
        "EXCLUDED_DIR_PARTS",
        set(deliverable_rules.EXCLUDED_DIR_PARTS) - {"temp", "tmp"},
    )
    monkeypatch.setattr(
        deliverable_rules,
        "INTERMEDIATE_KEYWORDS",
        tuple(word for word in deliverable_rules.INTERMEDIATE_KEYWORDS if word not in {"temp", "tmp"}),
    )


def _root(db, tmp_path):
    (tmp_path / "documents").mkdir()
    db.add(DeliverableRoot(label="Hermes 输出", path=str(tmp_path), enabled=True, depth=6))
    db.commit()


def _message(db, message_id: int, timestamp: float) -> None:
    db.add(
        MessageCache(
            hermes_message_id=message_id,
            session_id="session-x",
            role="user",
            content="做一份材料",
            content_hash=f"hash-{message_id}",
            timestamp=timestamp,
        )
    )
    db.commit()


def _task(db, title: str, message_id: int, started_at: float):
    task = create_task(
        db,
        TaskCreate(title=title, source_type="feishu_intent", started_at=started_at),
        source_message_ids=[message_id],
    )
    db.commit()
    return task


def _write(path, timestamp: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("content", encoding="utf-8")
    os.utime(path, (timestamp, timestamp))


def _bucket(tmp_path) -> "os.PathLike":
    return tmp_path / "documents" / "T0000-其他" / "其他资料"


def test_outputs_dropped_in_the_bucket_are_filed_and_registered(db, tmp_path):
    _root(db, tmp_path)
    now = time.time()
    started = now - 600
    _message(db, 5001, started)
    task = _task(db, "待归类归档测试", 5001, started + 60)
    report = _bucket(tmp_path) / "报告_v1.0.html"
    _write(report, started + 400)
    _write(_bucket(tmp_path) / "Readme.md", started + 401)
    old = _bucket(tmp_path) / "很久以前的文件.html"
    _write(old, now - 3 * 86_400)

    result = task_outputs.file_stray_outputs(db, now=now)

    assert result["moved"] == 1 and result["registered"] == 1
    folder = ensure_task_folder(db, task)
    assert (folder / "报告_v1.0.html").is_file()
    # A note about the bucket itself is not something the task produced.
    assert (_bucket(tmp_path) / "Readme.md").is_file()
    assert old.is_file() and not (folder / "很久以前的文件.html").exists()
    registered = db.query(Deliverable).filter_by(task_id=task.id).all()
    assert [item.title for item in registered] == ["报告_v1.0.html"]
    assert registered[0].is_final is True
    # Nothing is filed or registered twice.
    again = task_outputs.file_stray_outputs(db, now=now)
    assert again == {"moved": 0, "registered": 0, "tasks": 0}
    assert db.query(Deliverable).filter_by(task_id=task.id).count() == 1


def test_each_output_goes_to_the_task_that_was_running(db, tmp_path):
    _root(db, tmp_path)
    now = time.time()
    _message(db, 5001, now - 3000)
    _message(db, 5002, now - 1500)
    first = _task(db, "先做的任务", 5001, now - 2900)
    second = _task(db, "后做的任务", 5002, now - 1400)
    _write(_bucket(tmp_path) / "先做的报告.html", now - 2500)
    _write(_bucket(tmp_path) / "后做的报告.pdf", now - 1000)

    result = task_outputs.file_stray_outputs(db, now=now)

    assert result["moved"] == 2
    assert (ensure_task_folder(db, first) / "先做的报告.html").is_file()
    assert (ensure_task_folder(db, second) / "后做的报告.pdf").is_file()
    assert not (ensure_task_folder(db, first) / "后做的报告.pdf").exists()


def test_only_finished_documents_are_registered(db, tmp_path):
    _root(db, tmp_path)
    now = time.time()
    started = now - 600
    _message(db, 5001, started)
    task = _task(db, "登记范围测试", 5001, started + 60)
    folder = ensure_task_folder(db, task)
    _write(folder / "技术文件_v1.0.docx", started + 300)
    _write(folder / "技术文件_v1.0.pdf", started + 300)
    _write(folder / "P3_刊例价.png", started + 300)
    _write(folder / "草图A_第9页.png", started + 300)
    _write(folder / "Readme.md", started + 300)
    _write(folder / "_archive" / "旧版本.html", started + 300)

    registered = task_outputs.register_new_outputs(db, task, started)

    assert registered == 2
    titles = sorted(item.title for item in db.query(Deliverable).filter_by(task_id=task.id))
    assert titles == ["技术文件_v1.0.docx", "技术文件_v1.0.pdf"]
    assert task_outputs.register_new_outputs(db, task, started) == 0


def test_auto_created_task_titles_stay_short():
    from app.services.confirmation_service import _concise_title

    long_title = "基于投标文件要求写一份详细的、专业的、去AI味的高质量的投标技术文件，并生成word版docx文件"
    assert _concise_title(long_title) == "基于投标文件要求写一份详细的、专业的、去AI味的高质量的投标技术文件"
    assert _concise_title("客户AI安全需求评估报告") == "客户AI安全需求评估报告"
    assert _concise_title("  客户 AI 安全   需求评估报告 ") == "客户 AI 安全 需求评估报告"
    assert len(_concise_title("一二三四五六七八九十" * 8)) <= 40


def test_files_of_the_turn_join_the_task_the_marker_creates(db, tmp_path, monkeypatch):
    """Hermes finishes the work, then emits the marker: the files it wrote on
    the way already belong to the task that the marker creates."""
    from app.models import SessionCache, SyncState, Task
    from app.services import intent_service

    _root(db, tmp_path)
    now = time.time()
    db.add(SyncState(key="agent_marker_cursor.message_id", value="0"))
    db.add(SessionCache(id="session-marker", source="feishu", chat_id="oc_test"))
    _message(db, 7001, now - 120)
    db.add(
        MessageCache(
            hermes_message_id=7002,
            session_id="session-marker",
            role="assistant",
            content="已完成。\n[[WB_START: 安全方案制作]]",
            content_hash="hash-marker",
            timestamp=now - 20,
        )
    )
    db.commit()
    _write(_bucket(tmp_path) / "安全方案.html", now - 60)
    monkeypatch.setattr(intent_service, "send_text", lambda *args, **kwargs: {"ok": True})

    result = intent_service.scan_agent_markers(db)

    assert result["starts"] == 1
    task = db.query(Task).one()
    assert task.code == "T0001" and task.title == "安全方案制作"
    assert (ensure_task_folder(db, task) / "安全方案.html").is_file()
    assert not (_bucket(tmp_path) / "安全方案.html").exists()
    assert db.query(Deliverable).filter_by(task_id=task.id).count() == 1


def test_an_entry_registered_by_another_task_is_left_alone(db, tmp_path):
    _root(db, tmp_path)
    now = time.time()
    _message(db, 5001, now - 900)
    _message(db, 5002, now - 600)
    earlier = _task(db, "先建的任务", 5001, now - 800)
    later = _task(db, "后建的任务", 5002, now - 500)
    shared = _bucket(tmp_path) / "共用素材"
    _write(shared / "素材.html", now - 300)
    db.add(Deliverable(task_id=earlier.id, title="素材.html", path_or_url=str(shared / "素材.html")))
    db.commit()

    result = task_outputs.file_stray_outputs(db, now=now)

    assert result["moved"] == 0
    assert (shared / "素材.html").is_file()
    assert db.query(Deliverable).filter_by(task_id=later.id).count() == 0


def test_a_deliverable_follows_its_file_when_the_folder_is_renamed(db, tmp_path):
    _root(db, tmp_path)
    now = time.time()
    _message(db, 5001, now - 600)
    task = _task(db, "目录改名测试", 5001, now - 500)
    folder = ensure_task_folder(db, task)
    document = folder / "技术文件_v1.0.docx"
    _write(document, now - 100)
    db.add(
        Deliverable(
            task_id=task.id,
            title="技术文件_v1.0.docx",
            path_or_url=str(tmp_path / "documents" / "T0001-旧名字" / "技术文件_v1.0.docx"),
        )
    )
    db.commit()

    task_outputs.file_stray_outputs(db, now=now)

    item = db.query(Deliverable).filter_by(task_id=task.id).one()
    assert item.path_or_url == str(document) and item.exists_flag is True
    assert db.query(Deliverable).filter_by(task_id=task.id).count() == 1


def test_a_replayed_summary_does_not_move_when_the_work_began(db, tmp_path):
    _root(db, tmp_path)
    now = time.time()
    _message(db, 5001, now - 600)
    db.add(
        MessageCache(
            hermes_message_id=5002,
            session_id="session-x",
            role="user",
            content="[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted …",
            content_hash="hash-compaction",
            timestamp=now - 5 * 86_400,
        )
    )
    db.commit()
    task = _task(db, "压缩摘要测试", 5001, now - 500)
    task.source_message_ids = [5001, 5002]
    db.commit()

    assert abs(task_outputs.task_start(db, task) - (now - 600)) < 1

    old = _bucket(tmp_path) / "很久以前的东西.html"
    _write(old, now - 4 * 86_400)
    assert task_outputs.file_stray_outputs(db, now=now)["moved"] == 0
    assert old.is_file()

