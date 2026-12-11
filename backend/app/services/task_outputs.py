"""Outputs that landed outside their task folder, filed and registered by the workbench.

A task started in Feishu only gets its code and folder once Hermes has already
begun, and often finished, the work. With no folder to write to, Hermes drops
the files into an unclassified bucket ("T0000-其他/其他资料"). The workbench
knows which task was running at the time, so it moves those outputs into the
task folder and registers them itself instead of waiting for Hermes to migrate.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Deliverable, DeliverableRoot, FileIndex, MessageCache, Task, TaskEvent
from .deliverable_rules import classify_deliverable
from .deliverable_service import recompute_finals
from .file_service import attach_file, scan_root
from .task_folders import ensure_task_folder

logger = logging.getLogger(__name__)

# Where Hermes puts files that have no task folder yet.
STRAY_BUCKETS = (("T0000-其他", "其他资料"), ("_待归档",))
# Only clear finished documents are registered without a person confirming.
AUTO_EXTENSIONS = {
    ".html", ".htm", ".pptx", ".pdf", ".docx", ".doc", ".xlsx", ".xls", ".mp4",
}
PROCESS_WORDS = ("preview", "预览", "archive", "备份", "过程", "草图", "截图", "样图")
# A note about a bucket or a folder, not something the task produced.
NOTE_FILE = re.compile(r"^(?:_?readme|说明)", re.IGNORECASE)
LOOKBACK_SECONDS = 7 * 86_400
RECENT_SECONDS = 48 * 3600
# A task that never reports an end only owns outputs from its first hours.
OPEN_TASK_WINDOW = 6 * 3600


def outputs_root(db: Session) -> Path | None:
    root = db.scalar(
        select(DeliverableRoot).where(
            DeliverableRoot.enabled.is_(True),
            DeliverableRoot.label.like("%Hermes 输出%"),
        )
    )
    if root is None or not root.path:
        return None
    base = Path(root.path)
    documents = base / "documents"
    return documents if documents.is_dir() else base


def stray_buckets(db: Session) -> list[Path]:
    root = outputs_root(db)
    if root is None:
        return []
    return [bucket for bucket in (root.joinpath(*parts) for parts in STRAY_BUCKETS) if bucket.is_dir()]


def task_start(db: Session, task: Task) -> float:
    """When the work behind a task began: its earliest source message."""
    ids = [int(value) for value in (task.source_message_ids or []) if value]
    # A compaction summary is replayed with the time of the text it summarises,
    # so it must not decide when the work behind a task began.
    stamps = [
        value
        for value in db.scalars(
            select(MessageCache.timestamp).where(
                MessageCache.hermes_message_id.in_(ids),
                ~MessageCache.content.like("[CONTEXT COMPACTION%"),
            )
        )
        if value
    ] if ids else []
    if stamps:
        return min(stamps)
    return task.started_at or task.created_at or time.time()


def _inside(path: str, folder: Path) -> bool:
    prefix = os.path.normcase(str(folder)).rstrip(os.sep) + os.sep
    return os.path.normcase(path).startswith(prefix)


def _claimed_elsewhere(db: Session, entry: Path, task_id: int) -> bool:
    """A deliverable of another task already points into this entry."""
    for owner_id, path in db.execute(
        select(Deliverable.task_id, Deliverable.path_or_url).where(
            Deliverable.task_id != task_id
        )
    ):
        if path and _inside(path, entry):
            return True
    return False


def _windows(db: Session, now: float) -> list[tuple[Task, float, float]]:
    """(task, from, to) for every task that can own stray outputs, in time order."""
    tasks = [
        task
        for task in db.scalars(select(Task).where(Task.deleted_at.is_(None)))
        if task.auto_created or task.source_type in {"feishu_intent", "hermes_session"}
    ]
    starts = {task.id: task_start(db, task) for task in tasks}
    tasks = [task for task in tasks if now - starts[task.id] <= LOOKBACK_SECONDS]
    tasks.sort(key=lambda task: starts[task.id])
    windows: list[tuple[Task, float, float]] = []
    for index, task in enumerate(tasks):
        start = starts[task.id] - 60
        if task.ended_at:
            end = task.ended_at + 600
        else:
            end = start + OPEN_TASK_WINDOW
        if index + 1 < len(tasks):
            end = min(end, starts[tasks[index + 1].id] + 60)
        windows.append((task, start, max(end, start + 120)))
    return windows


def _auto_deliverable(folder: Path, path: Path) -> bool:
    """A finished document sitting in the task folder, not a preview or a note."""
    try:
        relative = path.relative_to(folder)
    except ValueError:
        return False
    name = path.name
    if path.suffix.lower() not in AUTO_EXTENSIONS:
        return False
    lowered = name.lower()
    if name.startswith(("_", ".", "~")) or "readme" in lowered:
        return False
    if any(word in lowered for word in PROCESS_WORDS):
        return False
    for part in relative.parts[:-1]:
        part_lower = part.lower()
        if part.startswith(("_", ".")) or any(word in part_lower for word in PROCESS_WORDS):
            return False
    info = classify_deliverable(str(path), name)
    return bool(info["ok"]) and not info["is_intermediate"]


def _relink_moved(db: Session, task: Task) -> int:
    """Point a deliverable at its file again after the task folder was renamed
    or the file moved within it (same file name, new location)."""
    folder = ensure_task_folder(db, task)
    if folder is None:
        return 0
    fixed = 0
    for item in db.scalars(select(Deliverable).where(Deliverable.task_id == task.id)):
        current = item.path_or_url or ""
        if not current or os.path.exists(current):
            continue
        candidate = folder / Path(current).name
        if candidate.is_file():
            item.path_or_url = str(candidate)
            item.exists_flag = True
            fixed += 1
    return fixed


def _register(db: Session, root: DeliverableRoot, task: Task, since: float) -> int:
    folder = ensure_task_folder(db, task)
    if folder is None:
        return 0
    known = {
        os.path.normcase(path)
        for path in db.scalars(select(Deliverable.path_or_url))
        if path
    }
    registered: list[str] = []
    for row in db.scalars(
        select(FileIndex).where(
            FileIndex.root_id == root.id, FileIndex.exists_flag.is_(True)
        )
    ):
        path = Path(row.path)
        if (row.mtime or 0) < since - 60 or not _inside(row.path, folder):
            continue
        if os.path.normcase(row.path) in known or not _auto_deliverable(folder, path):
            continue
        attach_file(db, row, task.id)
        known.add(os.path.normcase(row.path))
        registered.append(path.name)
    if registered:
        recompute_finals(db, task.id)
        shown = "、".join(registered[:3]) + ("…" if len(registered) > 3 else "")
        db.add(
            TaskEvent(
                task_id=task.id,
                type="deliverable_added",
                note=f"自动登记 {len(registered)} 个交付物：{shown}",
                actor="ai",
            )
        )
    return len(registered)


def _place(entry: Path, target: Path) -> str:
    """Move an entry next to its task's other files; keep both when names clash."""
    if not target.exists():
        shutil.move(str(entry), str(target))
        return "moved"
    if entry.is_file() and target.is_file():
        try:
            if entry.stat().st_size == target.stat().st_size:
                entry.unlink()
                return "duplicate"
        except OSError:
            return "kept"
    stem, suffix = target.stem, target.suffix
    copy_target = target.with_name(f"{stem}（归档副本）{suffix}")
    if copy_target.exists():
        return "kept"
    shutil.move(str(entry), str(copy_target))
    return "moved"


def file_stray_outputs(db: Session, *, now: float | None = None) -> dict[str, int]:
    """File everything recently dropped in the stray buckets and register it.

    Each entry goes to the task whose working window contains the entry's
    modification time. Entries outside every window stay where they are.
    """
    now = now or time.time()
    result = {"moved": 0, "registered": 0, "tasks": 0}
    root = db.scalar(
        select(DeliverableRoot).where(
            DeliverableRoot.enabled.is_(True),
            DeliverableRoot.label.like("%Hermes 输出%"),
        )
    )
    windows = _windows(db, now)
    if root is None or not windows:
        return result

    touched: set[int] = set()
    for bucket in stray_buckets(db):
        for entry in sorted(bucket.iterdir(), key=lambda item: item.stat().st_mtime if item.exists() else 0):
            if entry.name.startswith(".") or NOTE_FILE.match(entry.name):
                continue
            try:
                modified = entry.stat().st_mtime
            except OSError:
                continue
            if modified < now - LOOKBACK_SECONDS:
                continue
            owner = next(
                (task for task, start, end in windows if start <= modified < end),
                None,
            )
            if owner is None or _claimed_elsewhere(db, entry, owner.id):
                continue
            folder = ensure_task_folder(db, owner)
            if folder is None or _inside(str(entry), folder):
                continue
            outcome = _place(entry, Path(folder) / entry.name)
            if outcome != "moved":
                continue
            touched.add(owner.id)
            result["moved"] += 1
            db.add(
                TaskEvent(
                    task_id=owner.id,
                    type="deliverable_added",
                    note=f"从待归类目录归档：{entry.name}",
                    actor="ai",
                )
            )
    if touched:
        result["tasks"] = len(touched)
    # One scan covers the moved files and anything Hermes wrote straight into
    # a task folder; only tasks whose window reaches into the last days register.
    if touched or any(end >= now - RECENT_SECONDS for _task, _start, end in windows):
        try:
            scan_root(db, root)
        except Exception as exc:  # noqa: BLE001 - filing must not fail on an index error
            logger.warning("could not refresh the file index: %s", exc.__class__.__name__)
    db.flush()
    for task, start, end in windows:
        if task.id in touched or end >= now - RECENT_SECONDS:
            _relink_moved(db, task)
            result["registered"] += _register(db, root, task, start)
    return result


def register_new_outputs(db: Session, task: Task, since: float) -> int:
    """Register finished documents a run produced in the task's folder."""
    root = db.scalar(
        select(DeliverableRoot).where(
            DeliverableRoot.enabled.is_(True),
            DeliverableRoot.label.like("%Hermes 输出%"),
        )
    )
    if root is None:
        return 0
    scan_root(db, root)
    db.flush()
    return _register(db, root, task, since)
