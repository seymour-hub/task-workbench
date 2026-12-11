from __future__ import annotations

from app.schemas import TaskCreate
from app.services.task_codes import next_task_code, release_code
from app.services.task_service import create_task


def _output_root(db, tmp_path):
    from app.models import DeliverableRoot

    (tmp_path / "documents").mkdir()
    db.add(
        DeliverableRoot(label="Hermes 输出", path=str(tmp_path), enabled=True, depth=4)
    )
    db.commit()


def test_codes_are_sequential_not_id_based(db):
    first = create_task(db, TaskCreate(title="第一项工作"))
    db.commit()
    second = create_task(db, TaskCreate(title="第二项工作"))
    db.commit()

    assert first.code == "T0001"
    assert second.code == "T0002"
    assert next_task_code(db) == "T0003"


def test_a_deleted_task_gives_its_number_back(db):
    first = create_task(db, TaskCreate(title="会被删除的任务"))
    second = create_task(db, TaskCreate(title="后建的任务"))
    db.commit()
    assert (first.code, second.code) == ("T0001", "T0002")

    second.deleted_at = 1.0
    release_code(second)
    db.commit()

    assert next_task_code(db) == "T0002"


def test_compaction_closes_a_gap_in_the_middle(db, tmp_path):
    from app.models import Deliverable
    from app.services.task_codes import compact_task_codes
    from app.services.task_folders import ensure_task_folder

    _output_root(db, tmp_path)
    tasks = [create_task(db, TaskCreate(title=f"任务{index}")) for index in (1, 2, 3)]
    db.commit()
    folder = ensure_task_folder(db, tasks[2])
    document = folder / "报告.html"
    document.write_text("x", encoding="utf-8")
    db.add(Deliverable(task_id=tasks[2].id, title="报告.html", path_or_url=str(document)))
    tasks[1].deleted_at = 1.0
    release_code(tasks[1])
    db.commit()

    plan = compact_task_codes(db, apply=False)
    assert [(change["old"], change["new"]) for change in plan["changes"]] == [
        ("T0003", "T0002")
    ]
    assert tasks[2].code == "T0003"  # a dry run changes nothing

    result = compact_task_codes(db)
    db.commit()

    assert result["applied"] and result["folders_renamed"] == 1
    assert [task.code for task in (tasks[0], tasks[2])] == ["T0001", "T0002"]
    moved = tmp_path / "documents" / "T0002-任务3" / "报告.html"
    assert moved.is_file()
    assert db.query(Deliverable).one().path_or_url == str(moved)
    assert compact_task_codes(db, apply=False)["changes"] == []
    assert next_task_code(db) == "T0003"


def test_create_task_makes_output_folder(db, tmp_path):
    _output_root(db, tmp_path)

    task = create_task(db, TaskCreate(title="新建文件夹测试"))
    db.commit()

    folder = tmp_path / "documents" / f"{task.code}-新建文件夹测试"
    assert folder.is_dir()


def test_existing_folder_survives_title_change(db, tmp_path):
    from app.services.task_folders import ensure_task_folder

    _output_root(db, tmp_path)
    task = create_task(db, TaskCreate(title="旧标题"))
    db.commit()
    old = tmp_path / "documents" / f"{task.code}-旧标题"
    assert old.is_dir()

    task.title = "新标题"
    db.commit()
    again = ensure_task_folder(db, task)

    assert again == old
    assert not (tmp_path / "documents" / f"{task.code}-新标题").exists()
