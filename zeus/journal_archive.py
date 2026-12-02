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

import calendar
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


HISTORY_FILE = "history-index.json"
HISTORY_HOURLY_SEC = 48 * 3600


def _read_stats(record):
    path = record.get("stats_file")
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result and abs(result) != float("inf") else None


def _history_bucket(started, now):
    hourly = started >= now - HISTORY_HOURLY_SEC
    stamp = time.gmtime(started)
    if hourly:
        epoch = int(started // 3600 * 3600)
        key = time.strftime("%Y-%m-%d-%H", stamp)
        label = time.strftime("%d/%m %Hh", stamp)
        duration = 3600
        kind = "hour"
    else:
        epoch = calendar.timegm((stamp.tm_year, stamp.tm_mon, stamp.tm_mday,
                                 0, 0, 0, 0, 0, 0))
        key = time.strftime("%Y-%m-%d", stamp)
        label = time.strftime("%d/%m", stamp)
        duration = 86400
        kind = "day"
    return kind, key, epoch, label, duration


def build_history_index(root, *, now=None, archive_name: str = "journal-archive"):
    """Build a compact hourly/daily Outcome performance history.

    The live dashboard must not scan thousands of terminal journals. This
    index keeps only the numbers needed by the Performance view: volume, net,
    fees and fills per hour for the recent window and per day beyond it.
    """
    root = Path(root)
    now = time.time() if now is None else now
    buckets = {}
    seen = set()
    for folder in (root, root / archive_name):
        if not folder.is_dir():
            continue
        for path in _journal_paths(folder):
            if path.name in seen:
                continue
            seen.add(path.name)
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict) or record.get("account_kind") != "outcome":
                continue
            stats = _read_stats(record)
            started = _number(record.get("started")) or _number(stats.get("started"))
            if not started or started <= 0:
                continue
            volume = _number(stats.get("volume_usd"))
            if volume is None:
                volume = _number(stats.get("volume"))
            net = _number(stats.get("net_pnl"))
            fees = _number(stats.get("fees"))
            fills = _number(stats.get("fills"))
            complete = None not in (volume, net, fees, fills)
            if volume is None and net is None and fills is None:
                continue
            kind, key, epoch, label, duration = _history_bucket(started, now)
            bucket = buckets.setdefault(
                (kind, key), {"started": epoch, "label": label,
                              "duration": duration, "complete": True,
                              "volume": 0.0, "net": 0.0, "fees": 0.0, "fills": 0.0})
            bucket["volume"] += volume or 0.0
            bucket["net"] += net or 0.0
            bucket["fees"] += fees or 0.0
            bucket["fills"] += fills or 0.0
            bucket["complete"] = bucket["complete"] and complete
    rows = []
    for (kind, key), bucket in buckets.items():
        volume = bucket["volume"]
        net = bucket["net"]
        rows.append({
            "id": f"history-{kind}-{key}",
            "kind": "outcome", "strategy": "outcome",
            "name": f"Historique {bucket['label']}",
            "market": "", "phase": "stopped", "running": False,
            "cleanup_confirmed": True, "started": bucket["started"],
            "duration_sec": bucket["duration"], "volume_usd": volume,
            "net_pnl": net, "fees": bucket["fees"], "fills": bucket["fills"],
            "cost_per_1m": -net * 1e6 / volume if volume else None,
            "known_volume_usd": volume, "known_net_pnl": net,
            "known_fees": bucket["fees"], "known_fills": bucket["fills"],
            "accounting_complete": bucket["complete"], "stale": False,
            "position_usd": 0.0, "quotes": [],
            "config": {"strategy": "outcome", "outcome_side": ""},
        })
    rows.sort(key=lambda row: row["started"], reverse=True)
    target = root / HISTORY_FILE
    temp = root / (HISTORY_FILE + ".tmp")
    try:
        temp.write_text(json.dumps({"built_at": now, "sessions": rows}),
                        encoding="utf-8")
        temp.replace(target)
    except OSError as exc:
        logging.getLogger(__name__).warning("History index write failed: %s", exc)
    return rows


def load_history(root, days: int = 90, *, now=None):
    root = Path(root)
    try:
        payload = json.loads((root / HISTORY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = payload.get("sessions") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    now = time.time() if now is None else now
    cutoff = now - max(1, int(days)) * 86400
    return [row for row in rows if _number(row.get("started")) and row["started"] >= cutoff]

