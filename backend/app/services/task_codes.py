"""Sequential task codes (T0001, T0002, ...): active tasks are numbered 1..N."""

from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Deliverable, Task, TaskEvent


def _number(code: str | None) -> int | None:
    if not code or not code.startswith("T"):
        return None
    try:
        return int(code[1:])
    except ValueError:
        return None


def _active_numbers(db: Session) -> list[int]:
    numbers = (
        _number(code)
        for code in db.scalars(select(Task.code).where(Task.deleted_at.is_(None)))
    )
    return [number for number in numbers if number is not None]


def next_task_code(db: Session) -> str:
    """The code after the highest one among active tasks.

    A deleted or merged task gives its number back (see release_code), so the
    active tasks stay numbered without gaps at the end.
    """
    return f"T{max(_active_numbers(db), default=0) + 1:04d}"


def release_code(task: Task) -> str | None:
    """A task that is deleted or merged gives its number back."""
    code = task.code
    task.code = None
    return code


def plan_compaction(db: Session) -> list[dict]:
    """Renumber the active tasks 1..N in their current order: the changes only."""
    tasks = [
        task
        for task in db.scalars(select(Task).where(Task.deleted_at.is_(None)))
        if _number(task.code) is not None
    ]
    tasks.sort(key=lambda task: (_number(task.code) or 0, task.id))
    changes: list[dict] = []
    for index, task in enumerate(tasks, start=1):
        new = f"T{index:04d}"
        if task.code != new:
            changes.append(
                {"task_id": task.id, "title": task.title, "old": task.code, "new": new}
            )
    return changes


def _task_folder(db: Session, code: str) -> Path | None:
    from .task_outputs import outputs_root

    root = outputs_root(db)
    if root is None:
        return None
    for folder in root.glob(f"{code}-*"):
        if folder.is_dir():
            return folder
    return None


def compact_task_codes(db: Session, *, apply: bool = True) -> dict:
    """Close the gaps: active tasks get T0001..T000N and their folders follow."""
    changes = plan_compaction(db)
    result: dict = {
        "applied": False,
        "changes": changes,
        "folders_renamed": 0,
        "folders_kept": [],
    }
    if not apply or not changes:
        return result

    # Folders are looked up under the old codes, before any code changes.
    folders = {change["task_id"]: _task_folder(db, change["old"]) for change in changes}
    # Two phases, so no two rows carry the same code on the way.
    for offset, change in enumerate(changes):
        db.get(Task, change["task_id"]).code = f"__C{offset}"
    db.flush()
    for change in changes:
        task = db.get(Task, change["task_id"])
        task.code = change["new"]
        folder = folders[change["task_id"]]
        if folder is None:
            continue
        target = folder.with_name(change["new"] + folder.name[len(change["old"]) :])
        if target == folder or target.exists():
            continue
        try:
            folder.rename(target)
        except OSError:
            # Another program holds the folder; its files stay where they are.
            result["folders_kept"].append({"task": change["new"], "folder": str(folder)})
            continue
        result["folders_renamed"] += 1
        prefix = os.path.normcase(str(folder)) + os.sep
        for item in db.scalars(
            select(Deliverable).where(Deliverable.task_id == task.id)
        ):
            path = item.path_or_url or ""
            if os.path.normcase(path).startswith(prefix):
                item.path_or_url = str(target) + path[len(str(folder)) :]
        db.add(
            TaskEvent(
                task_id=task.id,
                type="note",
                note=f"编号紧凑：{change['old']} → {change['new']}",
                actor="me",
            )
        )
    db.flush()
    result["applied"] = True
    return result
