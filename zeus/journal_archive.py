"""Bound the tenant journal directory without deleting trading history.

Every Outcome rotation creates one session journal. Keeping every journal in
the tenant root makes each dashboard scan read thousands of files and can make
the live stream take seconds. Confirmed terminal journals are moved to a
sibling ``journal-archive`` directory which the session scan does not read.

The current logical sessions keep every leg: a group is active while one of its
journals is unconfirmed or while the supervisor/rotation controller still owns
it. The newest terminal journals stay available for the "Terminées" view.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path


def _journal_paths(root: Path):
    for path in root.glob("*.json"):
        stem = path.stem
        if len(stem) == 32 and all(ch in "0123456789abcdef" for ch in stem.lower()):
            yield path


def archive_terminal_journals(
    root,
    *,
    active_groups=(),
    active_sessions=(),
    keep_recent: int = 100,
    recent_sec: float = 7200.0,
    archive_name: str = "journal-archive",
    now: float | None = None,
) -> int:
    """Move old confirmed journals out of the scanned tenant root.

    Returns the number of moved files. A journal is kept when:
    - its logical group is still active (passed by the caller or unconfirmed),
    - its session is still attached (passed by the caller),
    - it started within ``recent_sec`` (covers a rotation between legs),
    - it is one of the ``keep_recent`` newest confirmed terminal journals.

    Corrupt/unreadable journals are always kept: moving an unknown file could
    hide an unresolved session.
    """
    root = Path(root)
    if not root.is_dir():
        return 0
    now = time.time() if now is None else now
    keep_groups = {str(value) for value in active_groups if value}
    keep_sessions = {str(value) for value in active_sessions if value}
    records = []
    for path in _journal_paths(root):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # unknown is not safe to archive
        if not isinstance(record, dict):
            continue
        config = record.get("config") if isinstance(record.get("config"), dict) else {}
        group = config.get("auto_group_id") or record.get("auto_group_id")
        session = record.get("session_id")
        try:
            started = float(record.get("started") or 0)
        except (TypeError, ValueError):
            started = 0.0
        # Unconfirmed journals pin their whole logical group. The current leg
        # is the one that must stay visible for recovery.
        if record.get("cleanup_confirmed") is not True:
            if group:
                keep_groups.add(str(group))
            if session:
                keep_sessions.add(str(session))
            continue
        records.append((started, path, group, session))

    # Keep a short recent window even for confirmed legs: a rotation can be
    # between the old worker's final journal and the successor's first write.
    recent_cutoff = now - max(0.0, float(recent_sec))
    terminal = []
    for started, path, group, session in records:
        if group and str(group) in keep_groups:
            continue
        if session and str(session) in keep_sessions:
            continue
        if started and started >= recent_cutoff:
            continue
        terminal.append((started, path))
    terminal.sort(key=lambda item: item[0], reverse=True)
    moved = 0
    for _, path in terminal[max(0, int(keep_recent)):]:
        target = root / archive_name / path.name
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            path.replace(target)
            moved += 1
        except OSError as exc:
            logging.getLogger(__name__).warning(
                "Journal archive skipped %s: %s", path.name, exc)
    if moved:
        logging.getLogger(__name__).info(
            "Archived %d terminal Outcome journals under %s", moved, root / archive_name)
    return moved
